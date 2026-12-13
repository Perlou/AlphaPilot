"""认证与授权服务：Argon2id、HS256 JWT（多密钥轮换）、API Key、RBAC（api.md §1.2 & §2.1）。"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from alphapilot.core.ids import new_id
from alphapilot.core.settings import Settings
from alphapilot.db.audit import append_audit_async
from alphapilot.services.errors import ConflictError, ForbiddenError, UnauthorizedError, ValidationServiceError

RoleName = Literal["researcher", "approver", "admin"]
ROLE_ORDER: dict[str, int] = {"researcher": 1, "approver": 2, "admin": 3}

_HASHER = PasswordHasher()


def has_role(role: str, required: RoleName) -> bool:
    """判断角色是否满足最低权限要求（researcher < approver < admin）。"""
    return ROLE_ORDER.get(role, 0) >= ROLE_ORDER[required]


def hash_password(password: str) -> str:
    """使用 Argon2id 对明文密码进行单向哈希。"""
    if len(password) < 8:
        raise ValidationServiceError("密码长度至少需要 8 位")
    return _HASHER.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    """校验明文密码与 Argon2id 哈希。"""
    try:
        return _HASHER.verify(password_hash, password)
    except VerifyMismatchError:
        return False
    except Exception:
        return False


@dataclass(frozen=True)
class Principal:
    """已认证请求主体（JWT Cookie 用户或 API Key 主体）。"""

    user_id: str
    username: str
    display_name: str
    role: RoleName
    auth_kind: Literal["jwt", "api_key"]
    api_key_id: int | None = None
    scopes: frozenset[str] = frozenset()
    token_version: int = 1

    @property
    def principal_id(self) -> str:
        return self.user_id if self.api_key_id is None else f"{self.user_id}:k{self.api_key_id}"

    @property
    def actor_str(self) -> str:
        return self.user_id if self.api_key_id is None else f"apikey:{self.api_key_id}"

    @property
    def can_read_holdout(self) -> bool:
        if self.auth_kind == "jwt":
            return True
        return "holdout:read" in self.scopes


class JWTKeyring:
    """支持无停机密钥轮换的 HS256 密钥环（格式 `kid1:secret1,kid2:secret2`）。"""

    def __init__(self, raw_keys: str) -> None:
        entries: list[tuple[str, str]] = []
        for item in raw_keys.split(","):
            s = item.strip()
            if not s:
                continue
            if ":" in s:
                kid, sec = s.split(":", 1)
                entries.append((kid.strip(), sec.strip()))
            else:
                entries.append(("v1", s))
        if not entries:
            raise ValueError("AP_JWT_KEYS 不能为空")
        self._primary_kid, self._primary_secret = entries[0]
        self._keys: dict[str, str] = dict(entries)

    @property
    def primary_kid(self) -> str:
        return self._primary_kid

    def encode(self, claims: dict[str, Any]) -> str:
        return jwt.encode(
            claims,
            self._primary_secret,
            algorithm="HS256",
            headers={"kid": self._primary_kid},
        )

    def decode(self, token: str) -> dict[str, Any]:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise UnauthorizedError("无效的 JWT 头部") from exc
        kid = header.get("kid")
        candidates: list[str] = []
        if isinstance(kid, str) and kid in self._keys:
            candidates.append(self._keys[kid])
        else:
            candidates.extend(self._keys.values())

        last_err: Exception | None = None
        for secret in candidates:
            try:
                decoded = jwt.decode(token, secret, algorithms=["HS256"])
                if isinstance(decoded, dict):
                    return decoded
            except jwt.ExpiredSignatureError as exc:
                raise UnauthorizedError("令牌已过期", error_type="token-expired") from exc
            except jwt.PyJWTError as exc:
                last_err = exc
        raise UnauthorizedError("令牌签名校验失败") from last_err


def generate_api_key() -> tuple[str, str, bytes]:
    """生成 API Key：`ap_<prefix8>_<secret32>`，返回 (明文, prefix8, sha256_bytes)。"""
    prefix = secrets.token_hex(4)  # 8 个十六进制字符
    secret_part = secrets.token_hex(16)  # 32 个十六进制字符
    full_key = f"ap_{prefix}_{secret_part}"
    digest = hashlib.sha256(full_key.encode("utf-8")).digest()
    return full_key, prefix, digest


def parse_api_key(raw_key: str) -> tuple[str, bytes]:
    """解析并计算传入 API Key 的 (prefix8, sha256_bytes)。"""
    parts = raw_key.strip().split("_")
    if len(parts) != 3 or parts[0] != "ap" or len(parts[1]) != 8 or len(parts[2]) < 16:
        raise UnauthorizedError("无效的 API Key 格式")
    digest = hashlib.sha256(raw_key.strip().encode("utf-8")).digest()
    return parts[1], digest


class AuthService:
    """用户管理、登录、Token 轮换与 API Key 鉴权服务。"""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._keyring = JWTKeyring(settings.jwt_keys.get_secret_value())

    @property
    def keyring(self) -> JWTKeyring:
        return self._keyring

    def issue_token_pair(
        self,
        *,
        user_id: str,
        role: RoleName,
        token_version: int,
    ) -> tuple[str, str, str, datetime]:
        """签发 (access_token, refresh_token, csrf_token, refresh_expires_at)。"""
        now = datetime.now(UTC)
        at_exp = now + timedelta(seconds=self._settings.access_token_ttl_s)
        rt_exp = now + timedelta(seconds=self._settings.refresh_token_ttl_s)
        at_jti = str(uuid.uuid4())
        rt_jti = str(uuid.uuid4())

        access = self._keyring.encode(
            {
                "sub": user_id,
                "role": role,
                "ver": token_version,
                "typ": "access",
                "jti": at_jti,
                "iat": int(now.timestamp()),
                "exp": int(at_exp.timestamp()),
            }
        )
        refresh = self._keyring.encode(
            {
                "sub": user_id,
                "role": role,
                "ver": token_version,
                "typ": "refresh",
                "jti": rt_jti,
                "iat": int(now.timestamp()),
                "exp": int(rt_exp.timestamp()),
            }
        )
        csrf = secrets.token_urlsafe(24)
        return access, refresh, csrf, rt_exp

    async def create_user(
        self,
        session: AsyncSession,
        *,
        username: str,
        display_name: str,
        password: str,
        role: RoleName = "researcher",
        actor: str = "cli:admin",
    ) -> dict[str, Any]:
        clean_user = username.strip()
        if not clean_user:
            raise ValidationServiceError("用户名不能为空")
        pw_hash = hash_password(password)
        uid = new_id("usr")
        try:
            row = (
                await session.execute(
                    text(
                        """
                        INSERT INTO ap.users (id, username, display_name, password_hash, role)
                        VALUES (:id, :u, :dn, :ph, CAST(:role AS ap.user_role))
                        RETURNING id, username::text AS username, display_name, role::text AS role,
                                  is_active, token_version, created_at
                        """
                    ),
                    {"id": uid, "u": clean_user, "dn": display_name.strip() or clean_user, "ph": pw_hash, "role": role},
                )
            ).one()
        except IntegrityError as exc:
            raise ConflictError(f"用户名已存在：{clean_user}", error_type="username-conflict") from exc

        await append_audit_async(
            session,
            actor=actor,
            action="user.create",
            subject=f"user:{uid}",
            after={"username": clean_user, "role": role},
        )
        return {
            "id": str(row.id),
            "username": str(row.username),
            "display_name": str(row.display_name),
            "role": str(row.role),
            "is_active": bool(row.is_active),
            "created_at": row.created_at.isoformat(),
        }

    async def login(
        self,
        session: AsyncSession,
        *,
        username: str,
        password: str,
        request_id: str | None = None,
    ) -> tuple[Principal, str, str, str]:
        row = (
            await session.execute(
                text(
                    """
                    SELECT id, username::text AS username, display_name, password_hash,
                           role::text AS role, is_active, token_version
                      FROM ap.users
                     WHERE username = :u
                    """
                ),
                {"u": username.strip()},
            )
        ).first()
        if row is None or not bool(row.is_active) or not verify_password(password, str(row.password_hash)):
            raise UnauthorizedError("用户名或密码错误", error_type="invalid-credentials")

        await session.execute(
            text("UPDATE ap.users SET last_login_at = now(), updated_at = now() WHERE id = :id"),
            {"id": str(row.id)},
        )
        role_val: RoleName = str(row.role)  # type: ignore[assignment]
        principal = Principal(
            user_id=str(row.id),
            username=str(row.username),
            display_name=str(row.display_name),
            role=role_val,
            auth_kind="jwt",
            token_version=int(row.token_version),
        )
        access, refresh, csrf, _ = self.issue_token_pair(
            user_id=principal.user_id,
            role=principal.role,
            token_version=principal.token_version,
        )
        await append_audit_async(
            session,
            actor=principal.user_id,
            action="auth.login",
            subject=f"user:{principal.user_id}",
            after={"username": principal.username},
            request_id=request_id,
        )
        return principal, access, refresh, csrf

    async def refresh(
        self,
        session: AsyncSession,
        *,
        refresh_token: str,
    ) -> tuple[Principal, str, str, str]:
        claims = self._keyring.decode(refresh_token)
        if claims.get("typ") != "refresh":
            raise UnauthorizedError("需要 refresh token")
        jti = uuid.UUID(str(claims["jti"]))
        user_id = str(claims["sub"])
        ver = int(claims.get("ver", 0))
        exp_ts = datetime.fromtimestamp(int(claims["exp"]), tz=UTC)

        revoked = (
            await session.execute(text("SELECT 1 FROM ap.revoked_tokens WHERE jti = :jti"), {"jti": jti})
        ).first()
        if revoked is not None:
            raise UnauthorizedError("refresh token 已被吊销", error_type="token-revoked")

        row = (
            await session.execute(
                text(
                    """
                    SELECT id, username::text AS username, display_name, role::text AS role,
                           is_active, token_version
                      FROM ap.users
                     WHERE id = :id
                    """
                ),
                {"id": user_id},
            )
        ).first()
        if row is None or not bool(row.is_active) or int(row.token_version) != ver:
            raise UnauthorizedError("用户已被禁用或令牌版本失效")

        # 吊销旧 refresh jti（单次轮换）
        await session.execute(
            text(
                """
                INSERT INTO ap.revoked_tokens (jti, user_id, expires_at)
                VALUES (:jti, :uid, :exp)
                ON CONFLICT (jti) DO NOTHING
                """
            ),
            {"jti": jti, "uid": user_id, "exp": exp_ts},
        )
        role_val: RoleName = str(row.role)  # type: ignore[assignment]
        principal = Principal(
            user_id=str(row.id),
            username=str(row.username),
            display_name=str(row.display_name),
            role=role_val,
            auth_kind="jwt",
            token_version=int(row.token_version),
        )
        access, new_refresh, csrf, _ = self.issue_token_pair(
            user_id=principal.user_id,
            role=principal.role,
            token_version=principal.token_version,
        )
        return principal, access, new_refresh, csrf

    async def logout(
        self,
        session: AsyncSession,
        *,
        refresh_token: str | None,
        actor: str,
        request_id: str | None = None,
    ) -> None:
        if refresh_token:
            try:
                claims = self._keyring.decode(refresh_token)
                jti = uuid.UUID(str(claims["jti"]))
                uid = str(claims["sub"])
                exp_ts = datetime.fromtimestamp(int(claims["exp"]), tz=UTC)
                await session.execute(
                    text(
                        """
                        INSERT INTO ap.revoked_tokens (jti, user_id, expires_at)
                        VALUES (:jti, :uid, :exp)
                        ON CONFLICT (jti) DO NOTHING
                        """
                    ),
                    {"jti": jti, "uid": uid, "exp": exp_ts},
                )
            except UnauthorizedError:
                # 已过期或无效的 refresh token 登出时视为幂等成功
                pass
        await append_audit_async(
            session,
            actor=actor,
            action="auth.logout",
            subject=f"user:{actor}",
            after={},
            request_id=request_id,
        )

    async def authenticate_access_token(self, session: AsyncSession, token: str) -> Principal:
        claims = self._keyring.decode(token)
        if claims.get("typ") != "access":
            raise UnauthorizedError("令牌类型非法")
        user_id = str(claims["sub"])
        ver = int(claims.get("ver", 0))
        row = (
            await session.execute(
                text(
                    """
                    SELECT id, username::text AS username, display_name, role::text AS role,
                           is_active, token_version
                      FROM ap.users
                     WHERE id = :id
                    """
                ),
                {"id": user_id},
            )
        ).first()
        if row is None or not bool(row.is_active) or int(row.token_version) != ver:
            raise UnauthorizedError("会话已失效，请重新登录")
        role_val: RoleName = str(row.role)  # type: ignore[assignment]
        return Principal(
            user_id=str(row.id),
            username=str(row.username),
            display_name=str(row.display_name),
            role=role_val,
            auth_kind="jwt",
            token_version=int(row.token_version),
        )

    async def authenticate_api_key(self, session: AsyncSession, raw_key: str) -> Principal:
        prefix, digest = parse_api_key(raw_key)
        row = (
            await session.execute(
                text(
                    """
                    SELECT k.id AS key_id, k.secret_sha256, k.role::text AS key_role, k.scopes,
                           k.expires_at, k.revoked_at,
                           u.id AS user_id, u.username::text AS username, u.display_name,
                           u.role::text AS user_role, u.is_active, u.token_version
                      FROM ap.api_keys k
                      JOIN ap.users u ON u.id = k.user_id
                     WHERE k.prefix = :prefix
                    """
                ),
                {"prefix": prefix},
            )
        ).first()
        if row is None or row.revoked_at is not None or not bool(row.is_active):
            raise UnauthorizedError("API Key 无效或已吊销")
        if row.expires_at is not None and row.expires_at <= datetime.now(UTC):
            raise UnauthorizedError("API Key 已过期")
        if not secrets.compare_digest(bytes(row.secret_sha256), digest):
            raise UnauthorizedError("API Key 校验失败")

        # 生效角色不得高于所属用户当前角色
        eff_role_str = (
            str(row.key_role) if ROLE_ORDER[str(row.key_role)] <= ROLE_ORDER[str(row.user_role)] else str(row.user_role)
        )
        eff_role: RoleName = eff_role_str  # type: ignore[assignment]
        await session.execute(
            text("UPDATE ap.api_keys SET last_used_at = now() WHERE id = :id"),
            {"id": int(row.key_id)},
        )
        return Principal(
            user_id=str(row.user_id),
            username=str(row.username),
            display_name=str(row.display_name),
            role=eff_role,
            auth_kind="api_key",
            api_key_id=int(row.key_id),
            scopes=frozenset(str(s) for s in (row.scopes or [])),
            token_version=int(row.token_version),
        )

    async def create_api_key(
        self,
        session: AsyncSession,
        *,
        user_id: str,
        user_role: RoleName,
        name: str,
        role: RoleName | None = None,
        scopes: list[str] | None = None,
        daily_trial_cap: int = 60,
        expires_in_days: int | None = None,
        actor: str | None = None,
    ) -> dict[str, Any]:
        eff_role: RoleName = role or user_role
        if ROLE_ORDER[eff_role] > ROLE_ORDER[user_role]:
            raise ForbiddenError("API Key 角色不能高于所属用户角色")
        clean_name = name.strip()
        if not clean_name:
            raise ValidationServiceError("API Key 名称不能为空")
        plaintext, prefix, digest = generate_api_key()
        expires_at = datetime.now(UTC) + timedelta(days=expires_in_days) if expires_in_days else None
        eff_scopes = list(dict.fromkeys(scopes or []))

        row = (
            await session.execute(
                text(
                    """
                    INSERT INTO ap.api_keys (
                      user_id, name, prefix, secret_sha256, role, scopes, daily_trial_cap, expires_at
                    ) VALUES (
                      :uid, :name, :prefix, :sha, CAST(:role AS ap.user_role), :scopes, :cap, :exp
                    )
                    RETURNING id, prefix, name, role::text AS role, scopes, daily_trial_cap, created_at, expires_at
                    """
                ),
                {
                    "uid": user_id,
                    "name": clean_name,
                    "prefix": prefix,
                    "sha": digest,
                    "role": eff_role,
                    "scopes": eff_scopes,
                    "cap": daily_trial_cap,
                    "exp": expires_at,
                },
            )
        ).one()

        await append_audit_async(
            session,
            actor=actor or user_id,
            action="apikey.create",
            subject=f"apikey:{int(row.id)}",
            after={"user_id": user_id, "prefix": prefix, "role": eff_role, "scopes": eff_scopes},
        )
        return {
            "id": int(row.id),
            "name": str(row.name),
            "prefix": str(row.prefix).strip(),
            "role": str(row.role),
            "scopes": list(row.scopes or []),
            "daily_trial_cap": int(row.daily_trial_cap),
            "created_at": row.created_at.isoformat(),
            "expires_at": row.expires_at.isoformat() if row.expires_at else None,
            "secret": plaintext,  # 仅创建时返回一次，绝不落库明文
        }

    async def list_api_keys(self, session: AsyncSession, *, user_id: str) -> list[dict[str, Any]]:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT id, name, prefix, role::text AS role, scopes, daily_trial_cap,
                           created_at, last_used_at, expires_at, revoked_at
                      FROM ap.api_keys
                     WHERE user_id = :uid
                     ORDER BY id DESC
                    """
                ),
                {"uid": user_id},
            )
        ).all()
        return [
            {
                "id": int(r.id),
                "name": str(r.name),
                "prefix": str(r.prefix).strip(),
                "role": str(r.role),
                "scopes": list(r.scopes or []),
                "daily_trial_cap": int(r.daily_trial_cap),
                "created_at": r.created_at.isoformat(),
                "last_used_at": r.last_used_at.isoformat() if r.last_used_at else None,
                "expires_at": r.expires_at.isoformat() if r.expires_at else None,
                "revoked_at": r.revoked_at.isoformat() if r.revoked_at else None,
            }
            for r in rows
        ]

    async def revoke_api_key(
        self,
        session: AsyncSession,
        *,
        user_id: str,
        key_id: int,
        is_admin: bool = False,
    ) -> bool:
        row = (
            await session.execute(
                text(
                    """
                    UPDATE ap.api_keys
                       SET revoked_at = now()
                     WHERE id = :kid AND revoked_at IS NULL
                       AND (:is_admin OR user_id = :uid)
                    RETURNING id
                    """
                ),
                {"kid": key_id, "is_admin": is_admin, "uid": user_id},
            )
        ).first()
        if row is None:
            return False
        await append_audit_async(
            session,
            actor=user_id,
            action="apikey.revoke",
            subject=f"apikey:{key_id}",
            after={"revoked": True},
        )
        return True
