import cv2
import numpy as np
from insightface.app import FaceAnalysis


# Load InsightFace model once
face_app = FaceAnalysis(
    name="buffalo_l",
    providers=["CPUExecutionProvider"]
)

face_app.prepare(ctx_id=-1)


def generate_embedding(image_data: bytes):
    """
    Detect one face in an image and generate its face embedding.
    """

    # Convert image bytes to NumPy array
    image_array = np.frombuffer(
        image_data,
        dtype=np.uint8
    )

    # Decode image using OpenCV
    frame = cv2.imdecode(
        image_array,
        cv2.IMREAD_COLOR
    )

    if frame is None:
        raise ValueError("Invalid image")


    # Detect faces
    faces = face_app.get(frame)


    # No face
    if len(faces) == 0:
        raise ValueError("No face detected")


    # More than one face
    if len(faces) > 1:
        raise ValueError(
            "Multiple faces detected. Please provide an image containing only one face"
        )


    # Get the detected face
    face = faces[0]


    # Generate embedding
    embedding = face.embedding

    if embedding is None:
        raise ValueError(
            "Face embedding could not be generated"
        )


    # Return normalized float32 embedding
    return embedding.astype(np.float32)


def compare_embeddings(embedding1, embedding2):
    """
    Compare two face embeddings using cosine similarity.
    """

    embedding1 = np.asarray(
        embedding1,
        dtype=np.float32
    )

    embedding2 = np.asarray(
        embedding2,
        dtype=np.float32
    )


    # Calculate cosine similarity
    similarity = np.dot(
        embedding1,
        embedding2
    ) / (
        np.linalg.norm(embedding1)
        * np.linalg.norm(embedding2)
    )


    return float(similarity)
def verify_face(
    captured_embedding,
    registered_embedding,
    threshold=0.60
):
    """
    Compare a captured face embedding with a
    registered face embedding.
    """

    similarity = compare_embeddings(
        captured_embedding,
        registered_embedding
    )

    is_match = similarity >= threshold

    return {
        "match": is_match,
        "similarity": similarity,
        "threshold": threshold
    }