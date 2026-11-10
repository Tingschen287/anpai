"""Local owner proof primitives and bot session identities. HTTP and browser cookies cannot
issue proofs."""

from .proofs import ProofAuthority, ProofError
from .sessions import SessionIdentities

__all__ = ["ProofAuthority", "ProofError", "SessionIdentities"]
