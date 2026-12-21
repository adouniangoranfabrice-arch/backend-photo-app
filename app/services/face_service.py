"""
Reconnaissance faciale (InsightFace / ArcFace).

- Le modèle est chargé à la première utilisation (et non au démarrage),
  pour que l'API démarre vite et n'utilise pas de mémoire inutilement.
- Les embeddings sont normalisés (norme = 1) : la similarité entre deux
  visages est donc un simple produit scalaire (similarité cosinus).
"""

import os
import threading
from datetime import datetime, timezone

import cv2
import numpy as np

# Modèle InsightFace : "buffalo_l" (précis, ~300 Mo) ou "buffalo_s" (léger)
FACE_MODEL_NAME = os.getenv("FACE_MODEL", "buffalo_l")

# Seuil de similarité cosinus pour considérer que c'est la même personne.
# ArcFace : ~0.30 permissif, ~0.40 équilibré, ~0.50 strict.
FACE_MATCH_THRESHOLD = float(os.getenv("FACE_MATCH_THRESHOLD", "0.40"))

# Taille max de l'image analysée (accélère fortement la détection)
MAX_ANALYSIS_SIDE = 1600

# Score minimal de détection pour garder un visage
MIN_DETECTION_SCORE = 0.5

_face_app = None
_lock = threading.Lock()


class _LightFaceApp:
    """
    Équivalent minimal de insightface.app.FaceAnalysis (même résultat),
    qui ne charge QUE le détecteur et le modèle de reconnaissance.

    FaceAnalysis ouvre tous les fichiers .onnx du pack, y compris le
    modèle 3D « 1k3d68 » (137 Mo) qui ne nous sert pas : le pic mémoire
    passe ainsi de ~515 Mo à ~140 Mo avec buffalo_s, ce qui tient dans
    les 512 Mo de l'offre gratuite de Render.
    """

    def __init__(self, det_model, rec_model):
        self.det_model = det_model
        self.rec_model = rec_model

    def get(self, img):
        from insightface.app.common import Face

        bboxes, kpss = self.det_model.detect(img, max_num=0, metric="default")
        faces = []

        for i in range(bboxes.shape[0]):
            face = Face(
                bbox=bboxes[i, 0:4],
                kps=None if kpss is None else kpss[i],
                det_score=bboxes[i, 4],
            )
            self.rec_model.get(img, face)  # calcule face.embedding
            faces.append(face)

        return faces


def _load_light_app():
    import glob

    from insightface import model_zoo
    from insightface.utils.storage import ensure_available

    model_dir = ensure_available("models", FACE_MODEL_NAME, root="~/.insightface")
    files = sorted(glob.glob(os.path.join(model_dir, "*.onnx")))

    # Choix par nom de fichier : ouvrir un fichier pour lire son type coûte de la RAM
    det_file = next(
        (f for f in files if os.path.basename(f).startswith(("det_", "scrfd"))), None
    )
    rec_file = next(
        (f for f in files if os.path.basename(f).startswith(("w600k", "glintr"))), None
    )

    if not det_file or not rec_file:
        return None

    providers = ["CPUExecutionProvider"]
    det_model = model_zoo.get_model(det_file, providers=providers)
    rec_model = model_zoo.get_model(rec_file, providers=providers)

    det_model.prepare(-1, input_size=(640, 640), det_thresh=MIN_DETECTION_SCORE)
    rec_model.prepare(-1)

    return _LightFaceApp(det_model, rec_model)


def get_face_app():
    """Charge le modèle une seule fois (thread-safe)."""

    global _face_app

    if _face_app is None:
        with _lock:
            if _face_app is None:
                app = _load_light_app()

                if app is None:
                    # Pack de modèles inhabituel : chargement standard
                    from insightface.app import FaceAnalysis

                    app = FaceAnalysis(
                        name=FACE_MODEL_NAME,
                        allowed_modules=["detection", "recognition"],
                        providers=["CPUExecutionProvider"],
                    )
                    app.prepare(ctx_id=-1, det_size=(640, 640))

                print(f"[faces] Modèle « {FACE_MODEL_NAME} » chargé", flush=True)
                _face_app = app

    return _face_app


def _decode_image(image_bytes: bytes) -> np.ndarray:
    image_array = np.frombuffer(image_bytes, dtype=np.uint8)

    # Les gros fichiers (jusqu'à 20 Mo, soit ~50 mégapixels) sont décodés
    # directement à taille réduite : décoder une photo de 50 Mpx en pleine
    # taille prend ~150 Mo de RAM, de quoi dépasser les 512 Mo de Render.
    # L'image est de toute façon ramenée à MAX_ANALYSIS_SIDE juste après.
    if len(image_bytes) > 12 * 1024 * 1024:
        flag = cv2.IMREAD_REDUCED_COLOR_4
    elif len(image_bytes) > 5 * 1024 * 1024:
        flag = cv2.IMREAD_REDUCED_COLOR_2
    else:
        flag = cv2.IMREAD_COLOR

    image = cv2.imdecode(image_array, flag)

    # Image trop petite une fois réduite (fichier lourd mais peu de pixels) :
    # on la relit en taille normale
    if image is not None and flag != cv2.IMREAD_COLOR and max(image.shape[:2]) < MAX_ANALYSIS_SIDE:
        image = cv2.imdecode(image_array, cv2.IMREAD_COLOR)

    if image is None:
        raise ValueError("Impossible de lire l'image")

    # Réduire les très grandes images
    height, width = image.shape[:2]
    scale = MAX_ANALYSIS_SIDE / max(height, width)

    if scale < 1:
        image = cv2.resize(
            image,
            (int(width * scale), int(height * scale)),
            interpolation=cv2.INTER_AREA,
        )

    return image


def detect_faces(image_bytes: bytes) -> list[dict]:
    """
    Détecte les visages d'une image.
    Retourne pour chaque visage sa position (en % de l'image),
    son score de détection et son embedding normalisé.
    """

    image = _decode_image(image_bytes)
    height, width = image.shape[:2]

    faces = get_face_app().get(image)

    results = []

    for face in faces:
        if float(face.det_score) < MIN_DETECTION_SCORE:
            continue

        x1, y1, x2, y2 = face.bbox.astype(float)

        results.append({
            # Coordonnées relatives (indépendantes de la taille de l'image)
            "x": max(0.0, x1 / width),
            "y": max(0.0, y1 / height),
            "width": (x2 - x1) / width,
            "height": (y2 - y1) / height,
            "confidence": float(face.det_score),
            "embedding": face.normed_embedding.astype(float).tolist(),
        })

    return results


def largest_face_embedding(image_bytes: bytes) -> np.ndarray | None:
    """Embedding du plus grand visage de l'image (pour un selfie)."""

    faces = detect_faces(image_bytes)

    if not faces:
        return None

    biggest = max(faces, key=lambda f: f["width"] * f["height"])

    return np.asarray(biggest["embedding"], dtype=np.float32)


def index_photo_faces(
    *,
    faces_collection,
    photos_collection,
    photo_id: str,
    event_id: str,
    image_bytes: bytes,
) -> int:
    """
    Détecte les visages d'une photo, les enregistre dans `faces`
    et marque la photo comme indexée. Retourne le nombre de visages.
    """

    from bson import ObjectId

    faces = detect_faces(image_bytes)
    now = datetime.now(timezone.utc)

    # Ré-indexation : on remplace les anciens visages de la photo
    faces_collection.delete_many({"photo_id": photo_id})

    if faces:
        faces_collection.insert_many([
            {
                "photo_id": photo_id,
                "event_id": event_id,
                "person_id": None,
                "model": FACE_MODEL_NAME,
                "created_at": now,
                **face,
            }
            for face in faces
        ])

    photos_collection.update_one(
        {"_id": ObjectId(photo_id)},
        {"$set": {
            "faces_indexed": FACE_MODEL_NAME,
            "faces_count": len(faces),
        }},
    )

    return len(faces)


def find_matching_photos(
    *,
    faces_collection,
    event_id: str,
    query_embedding: np.ndarray,
    threshold: float = FACE_MATCH_THRESHOLD,
) -> dict[str, float]:
    """
    Compare un visage à tous les visages d'un événement.
    Retourne {photo_id: meilleure_similarité} pour les photos au-dessus du seuil.
    """

    faces = list(faces_collection.find(
        {"event_id": event_id, "model": FACE_MODEL_NAME},
        {"photo_id": 1, "embedding": 1},
    ))

    if not faces:
        return {}

    matrix = np.asarray(
        [face["embedding"] for face in faces],
        dtype=np.float32,
    )

    # Similarité cosinus (embeddings déjà normalisés)
    similarities = matrix @ query_embedding

    matches: dict[str, float] = {}

    for face, score in zip(faces, similarities):
        score = float(score)

        if score < threshold:
            continue

        photo_id = face["photo_id"]

        if score > matches.get(photo_id, -1):
            matches[photo_id] = score

    return matches
