"""Share -> PlainProof, built and verified with the official pearl_mining bindings."""
from __future__ import annotations

import numpy as np

from . import protocol as P


class ProofBuilder:
    def __init__(self, A: np.ndarray, Bt: np.ndarray, k: int):
        import pearl_mining as pm  # official Rust bindings (py-pearl-mining)

        self.pm = pm
        self.A, self.Bt, self.k = A, Bt, k
        self._a_tree_key: bytes | None = None
        self._a_tree = None
        self._a_bytes = A.tobytes()
        self._bt_head = Bt[0, : P.NONCE_ELEMS].copy()

    def _bt_bytes(self, nonce: int) -> bytes:
        self.Bt[0, : P.NONCE_ELEMS] = np.frombuffer(P.encode_nonce(nonce), dtype=np.int8)
        try:
            return self.Bt.tobytes()
        finally:
            self.Bt[0, : P.NONCE_ELEMS] = self._bt_head

    def build(self, job_key: bytes, nonce: int, t_rows: int, t_cols: int):
        pm = self.pm
        m, k = self.A.shape
        n = self.Bt.shape[0]
        if self._a_tree_key != job_key:
            self._a_tree = pm.MerkleTree(data=self._a_bytes, key=job_key)
            self._a_tree_key = job_key
        b_tree = pm.MerkleTree(data=self._bt_bytes(nonce), key=job_key)
        rows, cols = P.tile_rows(t_rows), P.tile_cols(t_cols)
        a_proof = pm.MatrixMerkleProof(
            proof=self._a_tree.get_multileaf_proof(pm.MerkleTree.compute_leaf_indices_from_rows(rows, (m, k))),
            row_indices=rows,
        )
        b_proof = pm.MatrixMerkleProof(
            proof=b_tree.get_multileaf_proof(pm.MerkleTree.compute_leaf_indices_from_rows(cols, (n, k))),
            row_indices=cols,
        )
        return pm.PlainProof(m=m, n=n, k=k, noise_rank=P.RANK, a_merkle_proof=a_proof, bt_merkle_proof=b_proof, moe=None)

    def verify(self, cert_version: int, header_bytes: bytes, plain_proof, nbits: int | None):
        """Official verification; nbits overrides the header's bits (pool share target)."""
        pm = self.pm
        header = pm.IncompleteBlockHeader.from_bytes(header_bytes)
        pm.check_cert_version_eligible(cert_version, plain_proof)
        return pm.verify_plain_proof_for_cert_version(cert_version, header, plain_proof, nbits_override=nbits)
