from fastapi import FastAPI

app = FastAPI()

@app.get("/")
async def root():
    return {"status": "ok", "test": "vercel-fastapi"}

@app.get("/health")
async def health():
    return {"status": "ok"}