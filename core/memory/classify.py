"""Shareable memory kinds and exclusion reasons; nothing excluded is ever offered for migration."""
KINDS = ('preference', 'correction', 'project_constraint', 'external_pointer')
EXCLUDED_DIRS = {'06.team': 'team', 'studio': 'role'}  # team notes and the supervisor studio stay put
REASONS = ('role', 'team', 'sensitive', 'unrelated')


def frontmatter(text):
    """Flat `key: value` fields of a leading `---` block."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != '---':
        return {}
    fields = {}
    for line in lines[1:]:
        if line.strip() == '---':
            return fields
        key, sep, value = line.partition(':')
        if sep and key.strip():
            fields[key.strip()] = value.strip()
    return fields


def classify(entry, sensitive):
    """A shareable kind or an exclusion reason. Directory rules win; flagged content never migrates."""
    reasons = [EXCLUDED_DIRS[part] for part in entry.path.split('/')[:-1] if part in EXCLUDED_DIRS]
    if reasons:
        return reasons[0]
    if entry.text is None:
        return 'unrelated'
    if sensitive(entry.text):
        return 'sensitive'
    kind = frontmatter(entry.text).get('kind')
    return kind if kind in KINDS or kind in REASONS else 'unrelated'


def split(entries, sensitive):
    """(shareable (entry, kind) pairs, excluded {path, reason} rows) in path order."""
    shareable, excluded = [], []
    for entry in entries:
        kind = classify(entry, sensitive)
        if kind in KINDS:
            shareable.append((entry, kind))
        else:
            excluded.append({'path': entry.path, 'reason': kind})
    return shareable, excluded
