"""Documents: PDF, DOCX, Excel and images, converted inside a sandbox worker.

Every byte of a user's document is parsed only by a converter running in a short-lived, locked-down
worker process (see sandbox.py). The hub process moves bytes and formats text; it never imports a
document library. Converters are plain functions in modules of this package with the signature
`converter(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted` (see types.py).
"""
