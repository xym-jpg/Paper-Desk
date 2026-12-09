"""Paper identity rules shared by registration, lookup and historical imports."""
from collections import defaultdict
import re
from urllib.parse import unquote, unquote_plus, urlsplit, urlunsplit


ARXIV = re.compile(r'(\d{2}(?:0[1-9]|1[0-2])\.\d{4,5}|[a-z][a-z.-]*/\d{2}(?:0[1-9]|1[0-2])\d{3})(?:v[1-9]\d*)?', re.I)
DOI = re.compile(r'10\.\d{4,9}/[^\s]+', re.I)
TRACKERS = {'fbclid', 'gclid', 'msclkid'}


def arxiv_key(value):
    match = ARXIV.fullmatch(value)
    return ('arxiv', match.group(1).lower()) if match else None


def doi_key(value):
    if not DOI.fullmatch(value):
        return None
    lower = value.lower()
    if lower.startswith('10.48550/arxiv.'):
        known = arxiv_key(lower[len('10.48550/arxiv.'):])
        if known:
            return known
    return 'doi', lower


def link_key(value):
    address = value.strip()
    if not address or any(c.isspace() or ord(c)<32 for c in address):
        return None
    try:
        parsed = urlsplit(address)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        return None
    if parsed.scheme not in ('http', 'https') or not host or parsed.username is not None:
        return None
    standard = port is None or port == (443 if parsed.scheme == 'https' else 80)
    path = parsed.path
    if standard:
        if host in ('arxiv.org', 'www.arxiv.org', 'export.arxiv.org'):
            match = re.fullmatch(r'/(?:abs|pdf|html|format)/(.+?)(?:\.pdf)?/?', unquote(path), re.I)
            if match:
                identity = arxiv_key(match[1])
                if identity:
                    return identity
        if host in ('doi.org', 'dx.doi.org', 'www.doi.org'):
            identity = doi_key(unquote(path[1:]))
            if identity:
                return identity
    authority = ('['+host+']') if ':' in host else host
    if not standard:
        authority += ':'+str(port)
    query = []
    for part in parsed.query.split('&'):
        name = unquote_plus(part.partition('=')[0]).lower()
        if not name.startswith('utm_') and name not in TRACKERS:
            query.append(part)
    # Preserve paper-selecting query parameters, their order and fragment routes.
    # Fragments can identify different articles in the same single-page application.
    return 'url', urlunsplit((parsed.scheme, authority, path or '/', '&'.join(query), parsed.fragment))


def scoped_url_key(row):
    direction = row['direction'].strip().casefold()
    module = row['module'].strip().casefold()
    url = row['url'].strip()
    if not direction or not module or not url:
        return None
    # Some historical links do not have a canonical form. Their exact URL still counts.
    kind, value = link_key(url) or ('url', url)
    return direction, module, kind, value


def preview_key(payload):
    fields = {name: payload.get(name, '') for name in ('direction', 'module', 'url')}
    if not all(isinstance(value, str) for value in fields.values()):
        raise ValueError('调研方向、调研模块和原文链接须为文本。')
    excluded = payload.get('exclude_id')
    if excluded is not None and (type(excluded) is not int or not 1 <= excluded <= 9223372036854775807):
        raise ValueError('论文编号无效。')
    return scoped_url_key(fields), excluded


def summary(row):
    return {'id': row['id'], 'title': row['title'] or row['short_name'], 'direction': row['direction'],
            'module': row['module'], 'owner': row['owner']}


def find_matches(rows, key, exclude_id=None, old_key=None):
    # Editing metadata in a pre-existing collision must leave the original records usable.
    if key is None or key == old_key:
        return []
    matches = [dict(summary(row), reasons=[key[2]]) for row in rows
               if row['id'] != exclude_id and scoped_url_key(row) == key]
    return sorted(matches, key=lambda item: item['id'])


def duplicate_groups(rows):
    buckets = defaultdict(list)
    for row in rows:
        key = scoped_url_key(row)
        if key is not None:
            buckets[key].append(summary(row))
    groups = [{'reason': key[2], 'papers': sorted(papers, key=lambda item: item['id'])}
              for key, papers in buckets.items() if len(papers) > 1]
    return sorted(groups, key=lambda group: group['papers'][0]['id'])
