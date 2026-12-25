import httpx


class BackendError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class Backend:
    def __init__(self, config):
        self.http = httpx.AsyncClient(
            base_url=config.api_url,
            timeout=330,
            trust_env=False,
            headers={"Authorization": f"Bearer {config.internal_api_key.get_secret_value()}"},
        )

    async def call(self, method, path, **kwargs):
        try:
            r = await self.http.request(method, "/api/v1" + path, **kwargs)
            if r.is_error:
                try:
                    detail = r.json().get("detail", "api_error")
                except ValueError:
                    detail = "api_error"
                raise BackendError(str(detail)[:150])
            return r.json()
        except httpx.HTTPError as e:
            raise BackendError("backend_unavailable") from e

    async def close(self):
        await self.http.aclose()
