import uvicorn

from .app import HOST, PORT, app

if __name__ == '__main__':
    uvicorn.run(app, host=HOST, port=PORT, access_log=False, proxy_headers=False)
