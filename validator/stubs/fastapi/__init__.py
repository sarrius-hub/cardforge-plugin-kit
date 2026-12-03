"""Stand-in for the few FastAPI names the copied files import. Only the validator's check runs; no route is ever served."""
class HTTPException(Exception):
    def __init__(self, status_code=500, detail=""):
        super().__init__(detail)
        self.status_code, self.detail = status_code, detail
class APIRouter:
    def _deco(self, *a, **k):
        return lambda fn: fn
    get = post = put = delete = _deco
def Depends(x=None):
    return x
class Request:
    pass
class PlainTextResponse:
    pass
