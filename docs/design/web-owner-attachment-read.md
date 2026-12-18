# Browser owner-only attachment read (local proposal)

Scope: retained attachment rendering and saving from FR-8.40 and FR-8.50
under AMEND-22 R1/R5/R8 and D96/D100. RFC-0004's six legacy routes, native
tokens, the admin plane and deferred cross-device sharing are unchanged.
There is no original-image recovery.

1. Use explicit same-origin HTTPS OPTIONS /ui/blob/read. The response
   advertises X-Vade-Blob-Read: owner-post-v1 only on a same-origin fetch
   from an exact allowlisted HTTPS Origin. Absence means unsupported.
   Discovery neither authenticates nor authorizes a read.
2. POST /ui/blob/read is a read. Same-origin browser GET/HEAD need not
   send Origin, so this route deliberately uses POST with the existing
   cookie gates unchanged. Send JSON with exactly file_id and variant
   (stored or thumbnail), at most 512 bytes within five seconds. No query string, range,
   encodings, conditional headers, or Authorization. A live data-plane
   cookie, bound double-submit CSRF, exact allowlisted HTTPS Origin, and
   Sec-Fetch-Site: same-origin are all required. The credential is checked
   again after body receipt. Bytes already authorized cannot be recalled
   on logout.
3. Compare the server-minted cookie-session device ID to the blob owner
   before any metadata/state/variant or filesystem access. Foreign and
   unknown IDs return the same 404 regardless of attach.read_scope. A fresh
   pairing has a new owner and cannot inherit old owner bytes. Explicit
   read-only sessions can read their own retained, clean blobs; uploads
   and other writes remain gated. The store is private to Core. The read route
   checks the retained file before opening a thumbnail and, on a cache miss,
   derives in memory without writing a cache file or changing blob state.
4. A 200 returns X-Vade-Blob-Read, X-Vade-File-Id, X-Vade-Blob-Variant,
   Content-Length, an attachment filename, and an ETag keyed to stored
   SHA ("sha256:<sha>" or "sha256:<sha>-thumb"). Thumbnail is the existing
   optional WebP derivative, not a second ID. Only retained approved
   image media types can be rendered; other retained files are served as
   application/octet-stream for saving. No-store, same-origin resource
   policy, sandbox CSP and nosniff apply. If the thumbnail codec is absent,
   show the attachment type icon.
5. The proposed extension is separate from native aliases under
   schema/rpc.json http_endpoints.browser_owner_read. It adds no C-05
   method. Client interop, security review and publication remain separate.
