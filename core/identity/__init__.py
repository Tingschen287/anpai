"""Local owner proof primitives. HTTP and browser cookies cannot issue proofs."""

from .proofs import ProofAuthority, ProofError

__all__ = ["ProofAuthority", "ProofError"]
