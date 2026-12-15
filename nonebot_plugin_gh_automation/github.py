from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote

import httpx
from pydantic import AwareDatetime, BaseModel, Field, TypeAdapter

API_ROOT = "https://api.github.com"
PAGE_SIZE = 100


class Asset(BaseModel):
    id: int
    name: str
    size: int = Field(ge=0)
    state: str
    digest: str | None = None
    browser_download_url: str | None = None


class Release(BaseModel):
    id: int
    tag_name: str
    draft: bool
    prerelease: bool
    published_at: AwareDatetime | None
    assets: list[Asset]


RELEASES = TypeAdapter(list[Release])
ASSETS = TypeAdapter(list[Asset])


class GitHubError(RuntimeError):
    pass


class GitHub:
    def __init__(self, client: httpx.AsyncClient, token: str | None, max_bytes: int, *, mirror: str | None = None):
        self.client = client
        self.max_bytes = max_bytes
        self.mirror = mirror
        self.headers = {
            "User-Agent": "nonebot-plugin-gh-automation",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token:
            self.headers["Authorization"] = f"Bearer {token}"
        self.pages: dict[tuple[str, int], tuple[str, list[Release], bool]] = {}

    @staticmethod
    def _check_status(response: httpx.Response, operation: str, *, service: str = "GitHub") -> None:
        if response.is_success:
            return
        hints = ""
        for name in ("Retry-After", "X-RateLimit-Remaining", "X-RateLimit-Reset"):
            if (value := response.headers.get(name)) and value.isdecimal():
                hints += f"，{name}={value}"
        # Do not include signed asset redirect URLs in exceptions or logs.
        raise GitHubError(f"{operation}失败：{service} 返回 HTTP {response.status_code}{hints}")

    async def _get(
        self, path: str, *, operation: str, params: dict[str, int] | None = None, etag: str | None = None,
    ) -> httpx.Response:
        headers = {**self.headers, "Accept": "application/vnd.github+json"}
        if etag is not None:
            headers["If-None-Match"] = etag
        try:
            return await self.client.get(
                f"{API_ROOT}{path}", params=params, headers=headers, follow_redirects=True,
            )
        except httpx.RequestError as exc:
            raise GitHubError(f"{operation}失败：{type(exc).__name__}") from None

    async def get_release(self, repo: str, version: str) -> Release:
        if version == "latest":
            suffix = "latest"
        else:
            tag = version.removeprefix("tag:")
            if tag in {"", ".", ".."}:
                raise GitHubError("请提供有效的 Release tag")
            suffix = f"tags/{quote(tag, safe='')}"
        response = await self._get(f"/repos/{repo}/releases/{suffix}", operation="查询 GitHub Release")
        if response.status_code == 404:
            raise GitHubError("找不到该 Release，或当前凭据无法访问仓库")
        self._check_status(response, "查询 GitHub Release")
        release = Release.model_validate_json(response.content)
        if release.draft or release.published_at is None:
            raise GitHubError("不能抓取尚未发布的 Release")
        return release

    async def release_assets(self, repo: str, release_id: int) -> list[Asset]:
        assets: dict[int, Asset] = {}
        page = 1
        while True:
            response = await self._get(
                f"/repos/{repo}/releases/{release_id}/assets",
                operation="列出 GitHub Release 附件",
                params={"page": page, "per_page": PAGE_SIZE},
            )
            self._check_status(response, "列出 GitHub Release 附件")
            batch = ASSETS.validate_json(response.content)
            assets.update((asset.id, asset) for asset in batch if asset.state == "uploaded")
            if len(batch) < PAGE_SIZE and "next" not in response.links:
                return list(assets.values())
            page += 1

    async def releases(self, repo: str) -> list[Release]:
        releases: dict[int, Release] = {}
        page = 1
        while True:
            key = (repo, page)
            cached = self.pages.get(key)
            response = await self._get(
                f"/repos/{repo}/releases",
                operation="列出 GitHub Release",
                params={"page": page, "per_page": PAGE_SIZE},
                etag=cached[0] if cached is not None else None,
            )
            if response.status_code == 304 and cached is not None:
                _, batch, has_next = cached
            else:
                self._check_status(response, "列出 GitHub Release")
                batch = RELEASES.validate_json(response.content)
                # A full last page can stay unchanged while a new page appears.
                has_next = len(batch) == PAGE_SIZE or "next" in response.links
                if etag := response.headers.get("ETag"):
                    self.pages[key] = (etag, batch, has_next)
                else:
                    self.pages.pop(key, None)
            releases.update((release.id, release) for release in batch)
            if not has_next:
                return list(releases.values())
            page += 1

    async def _mirror_url(self, repo: str, asset: Asset) -> str | None:
        if self.mirror is None or not asset.browser_download_url:
            return None
        try:
            url = httpx.URL(asset.browser_download_url)
        except httpx.InvalidURL:
            return None
        path = url.raw_path.decode("ascii")
        if (
            url.scheme != "https" or url.netloc != b"github.com" or url.userinfo or url.query or url.fragment
            or not path.lower().startswith(f"/{repo.lower()}/releases/download/")
        ):
            return None

        # A private asset also has a browser_download_url. Verify visibility before sharing it.
        try:
            response = await self._get(f"/repos/{repo}", operation="查询 GitHub 仓库可见性")
            if not response.is_success:
                return None
            metadata = response.json()
        except (GitHubError, ValueError):
            return None
        if not isinstance(metadata, dict) or metadata.get("private") is not False:
            return None
        if metadata.get("visibility", "public") != "public":
            return None
        return self.mirror + path.lstrip("/")

    async def download(
        self, repo: str, asset: Asset, destination: Path, *, on_progress: Callable[[int], None] | None = None,
    ) -> None:
        if asset.size > self.max_bytes:
            raise GitHubError(f"附件大小 {asset.size} 字节，超过配置上限 {self.max_bytes} 字节")
        mirror_url = await self._mirror_url(repo, asset)
        headers = {"Accept": "application/octet-stream", "Accept-Encoding": "identity"}
        if mirror_url is not None:
            url = mirror_url
            operation = "通过镜像下载附件"
            service = "镜像"
        else:
            url = f"{API_ROOT}/repos/{repo}/releases/assets/{asset.id}"
            operation = "下载附件"
            service = "GitHub"
            headers.update(self.headers)
        checksum = hashlib.sha256() if (asset.digest or "").startswith("sha256:") else None
        count = 0
        try:
            async with self.client.stream("GET", url, headers=headers, follow_redirects=True) as response:
                self._check_status(response, operation, service=service)
                with destination.open("xb") as file:
                    async for chunk in response.aiter_bytes(chunk_size=128 * 1024):
                        count += len(chunk)
                        if count > asset.size or count > self.max_bytes:
                            raise GitHubError("下载内容超出 GitHub 标注的附件大小或配置上限")
                        file.write(chunk)
                        if checksum is not None:
                            checksum.update(chunk)
                        if on_progress is not None:
                            on_progress(count)
        except httpx.RequestError as exc:
            raise GitHubError(f"{operation}失败：{type(exc).__name__}") from None
        if count != asset.size:
            raise GitHubError(f"附件下载不完整：预期 {asset.size} 字节，实际 {count} 字节")
        if checksum and f"sha256:{checksum.hexdigest()}" != asset.digest:
            raise GitHubError("附件 SHA-256 与 GitHub 提供的摘要不一致")
