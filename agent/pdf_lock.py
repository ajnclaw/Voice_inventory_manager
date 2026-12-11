# pdf_lock.py
#
# PyMuPDF must not be used from two threads at once, and the server handles
# each request in its own thread. Hold this around PyMuPDF work only, never
# around an LLM call, or one import would hold up everybody's bill PDFs.

import threading

PDF_LOCK = threading.RLock()
