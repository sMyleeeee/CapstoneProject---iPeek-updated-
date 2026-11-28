/**
 * consent-text.js
 * ---------------
 * SINGLE SOURCE OF TRUTH for the submission-time public-PDF consent
 * statement shown at Step 3 of the Submit Research flow (upload.html).
 *
 * Two choices only, matching what the backend actually enforces:
 * - Permit public viewing: approved students and librarians can read the
 *   whole paper as watermarked page images in the view-only reader.
 * - Do not permit public viewing: other students cannot open the reader;
 *   the owner and librarians still can.
 *
 * Rendered with textContent + white-space:pre-wrap (never innerHTML),
 * matching the XSS-safe pattern used across the app.
 */
const PUBLIC_PDF_CONSENT_STATEMENT = `Public Availability of Your Research — Please Read Before Submitting

Choose whether other students and librarians may read your approved paper in iPeek's view-only reader.

Permit public viewing:
- Approved students and librarians may read the full paper as watermarked page images.
- The reader shows the viewer's email and the date. Screenshots cannot be prevented.

Do not permit public viewing:
- Other students cannot open the full paper in the reader; you and librarian can still read it.`;
