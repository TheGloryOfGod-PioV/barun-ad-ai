"""Small immutable in-memory index. Only public reference material is indexed."""
from math import dist


class VectorIndex:
    def __init__(self, ids, vectors, parts=None):
        self.rows = tuple(zip(ids, vectors, parts or [""] * len(ids), strict=True))

    def query(self, *, query_embeddings, n_results, where=None, include=None):
        allowed = set(where["part"]["$in"]) if where else None
        entries = [(key, vec) for key, vec, part in self.rows
                   if allowed is None or part in allowed]
        ids, distances = [], []
        for query in query_embeddings:
            # Squared Euclidean distance, as used for the previous unit vectors.
            ranking = sorted(((dist(query, vec) ** 2, key) for key, vec in entries),
                             key=lambda pair: pair[0])[:n_results]
            ids.append([key for _, key in ranking])
            distances.append([d for d, _ in ranking])
        return {"ids": ids, "distances": distances}
