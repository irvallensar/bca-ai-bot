import os
import uvicorn

# Resolved zero-config ASGI entrypoint for Vercel Python Functions (FastAPI)
from bot import app  # noqa: F401

if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port, reload=False)
