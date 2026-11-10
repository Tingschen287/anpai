"""Unified message channel. See channel.py for the envelope, dedupe and anti-loop rules."""

from .channel import (KINDS, MAX_HOP, TRUST, Actor, Channel, ChannelError, WakeLimit,
                      pair_id)

__all__ = ['KINDS', 'MAX_HOP', 'TRUST', 'Actor', 'Channel', 'ChannelError', 'WakeLimit',
           'pair_id']
