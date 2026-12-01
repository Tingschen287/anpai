"""Memory migration preview: scan a CLI cache, classify each Markdown file, build per-item proposals.

Previewing reads the cache and stores content-addressed copies in the service's own content
store; the shared area (03.knowledge/memory) and the source tree are never written.
"""
from .classify import EXCLUDED_DIRS, KINDS, REASONS, classify, frontmatter, split
from .preview import TARGET, added, build, document
from .scan import check_root, scan


def preview(root, sensitive, save):
    """(preview id, output text) for the cache at root.

    sensitive(text) flags content that must not migrate; save(text) stores filtered text and
    returns its content ref. The preview id is the content hash of the saved body, so a later
    proposer can reload it by id.
    """
    shareable, excluded = split(scan(root), sensitive)
    return document(*build(shareable, excluded, save), save)
