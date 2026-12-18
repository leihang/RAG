"""管理台提示词模板：列表 / 保存 / 恢复默认。

权限：读 ``rag:playground:run``；写仅 ``super_admin``。
落盘：``{data_dir}/prompts/overrides.json``，热读，无需重启。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ekbs.api.auth import INTERNAL_TOKEN_HEADER, INTERNAL_USER_HEADER
from ekbs.api.qa import _authenticate
from ekbs.authz import SUPER_ADMIN
from ekbs.errors import PermissionDenied
from ekbs.prompts import get_prompt_revision, list_prompts, reset_prompt, upsert_prompt

router = APIRouter(tags=["prompts"])


def _h(
    authorization: str | None, token: str | None, user_id: str | None
) -> dict[str, str | None]:
    return {
        "authorization": authorization,
        INTERNAL_TOKEN_HEADER.lower(): token,
        INTERNAL_USER_HEADER.lower(): user_id,
    }


def _principal(request: Request, headers: dict[str, str | None], code: str) -> tuple[Any, Any]:
    runtime = request.app.state.runtime
    user = _authenticate(request, headers)
    try:
        principal = runtime.authz.require(user.user_id, code)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return user, principal


def _require_super_admin(principal: Any) -> None:
    if SUPER_ADMIN not in getattr(principal, "roles", ()):
        raise HTTPException(status_code=403, detail="仅超级管理员可修改提示词模板")


@router.get("/admin/prompts")
async def admin_list_prompts(
    request: Request,
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    x_internal_user_id: str | None = Header(default=None, alias=INTERNAL_USER_HEADER),
) -> JSONResponse:
    """列出提示词模板及当前覆盖状态。"""
    _principal(
        request,
        _h(authorization, x_internal_token, x_internal_user_id),
        "rag:playground:run",
    )
    items = list_prompts()
    return JSONResponse(
        {
            "items": items,
            "answer_prompt_revision": get_prompt_revision(),
            "count": len(items),
        }
    )


class PromptUpsertBody(BaseModel):
    body: str = Field(min_length=1, max_length=200_000)


@router.put("/admin/prompts/{key:path}")
async def admin_upsert_prompt(
    key: str,
    payload: PromptUpsertBody,
    request: Request,
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    x_internal_user_id: str | None = Header(default=None, alias=INTERNAL_USER_HEADER),
) -> JSONResponse:
    """保存指定提示词模板，仅超级管理员可修改。"""
    user, principal = _principal(
        request,
        _h(authorization, x_internal_token, x_internal_user_id),
        "rag:playground:run",
    )
    _require_super_admin(principal)
    try:
        item = upsert_prompt(key, payload.body, actor=str(user.user_id))
    except KeyError:
        raise HTTPException(status_code=404, detail=f"unknown prompt key: {key}") from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    return JSONResponse(
        {
            "item": item,
            "answer_prompt_revision": get_prompt_revision(),
        }
    )


@router.post("/admin/prompts/{key:path}/reset")
async def admin_reset_prompt(
    key: str,
    request: Request,
    authorization: str | None = Header(default=None),
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    x_internal_user_id: str | None = Header(default=None, alias=INTERNAL_USER_HEADER),
) -> JSONResponse:
    """恢复指定提示词模板的内置默认内容。"""
    user, principal = _principal(
        request,
        _h(authorization, x_internal_token, x_internal_user_id),
        "rag:playground:run",
    )
    _require_super_admin(principal)
    try:
        item = reset_prompt(key, actor=str(user.user_id))
    except KeyError:
        raise HTTPException(status_code=404, detail=f"unknown prompt key: {key}") from None
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    return JSONResponse(
        {
            "item": item,
            "answer_prompt_revision": get_prompt_revision(),
        }
    )
