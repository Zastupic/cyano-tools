"""
Helpers for the export tests (paths + multipart upload).

Kept in a uniquely named module: `from conftest import …` is ambiguous when the whole
tests/ tree runs, because tests/e2e/conftest.py is also importable as `conftest`.
"""

import io
import os

ROOT = os.path.join(os.path.dirname(__file__), '..')
EXAMPLES = os.path.join(ROOT, 'website', 'static', 'files', 'examples')


def upload_files(client, endpoint, file_field, file_paths, extra_fields=None):
    """POST multipart files with the Flask test client and return the response."""
    data = dict(extra_fields or {})
    data[file_field] = [(io.BytesIO(open(p, 'rb').read()), os.path.basename(p)) for p in file_paths]
    return client.post(endpoint, data=data, content_type='multipart/form-data')
