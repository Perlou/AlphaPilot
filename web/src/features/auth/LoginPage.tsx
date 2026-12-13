/**
 * 登录页（frontend.md §5：httpOnly Cookie + CSRF，前端不存 JWT）。
 */

import { useState, type FormEvent } from "react";
import { Navigate, useNavigate, useSearchParams } from "react-router";
import { ProblemError } from "../../api/problem";
import { useLogin, useMe } from "../../api/queries";

export function LoginPage() {
  const { data: me } = useMe();
  const login = useLogin();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const next = params.get("next") || "/";

  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [errMsg, setErrMsg] = useState<string | null>(null);

  if (me) {
    return <Navigate to={next.startsWith("/") ? next : "/"} replace />;
  }

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setErrMsg(null);
    if (!username.trim() || !password) {
      setErrMsg("请输入用户名和密码");
      return;
    }
    try {
      await login.mutateAsync({ username: username.trim(), password });
      navigate(next.startsWith("/") ? next : "/", { replace: true });
    } catch (err) {
      if (err instanceof ProblemError && err.status === 429) {
        setErrMsg("登录过于频繁，请稍后再试");
      } else {
        setErrMsg("用户名或密码错误");
      }
    }
  };

  return (
    <div className="flex min-h-screen items-center justify-center bg-[var(--surface-0)] px-4">
      <div className="w-full max-w-sm rounded-2xl border border-[var(--border-1)] bg-[var(--surface-2)] p-6 shadow-sm">
        <div className="mb-6 flex items-center gap-2.5">
          <span className="flex h-9 w-9 items-center justify-center rounded-xl bg-slate-900 text-sm font-bold text-sky-400">
            AP
          </span>
          <div>
            <h1 className="text-lg font-semibold text-[var(--ink-1)]">AlphaPilot 控制台</h1>
            <p className="text-xs text-[var(--ink-muted)]">AI 副驾驶研究 · 人类机长把关</p>
          </div>
        </div>

        <form onSubmit={onSubmit} className="space-y-4">
          <div>
            <label htmlFor="ap-username" className="mb-1 block text-xs font-medium text-[var(--ink-2)]">
              用户名
            </label>
            <input
              id="ap-username"
              type="text"
              autoComplete="username"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              placeholder="例如 admin"
              className="w-full rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-3 py-2 text-sm text-[var(--ink-1)] focus:border-sky-500 focus:outline-none"
            />
          </div>

          <div>
            <label htmlFor="ap-password" className="mb-1 block text-xs font-medium text-[var(--ink-2)]">
              密码
            </label>
            <input
              id="ap-password"
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              className="w-full rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-3 py-2 text-sm text-[var(--ink-1)] focus:border-sky-500 focus:outline-none"
            />
          </div>

          {errMsg && (
            <div role="alert" className="rounded-lg border border-red-300 bg-red-50 px-3 py-2 text-xs text-red-800">
              {errMsg}
            </div>
          )}

          <button
            type="submit"
            disabled={login.isPending}
            className="w-full rounded-lg bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-50 dark:bg-sky-600 dark:hover:bg-sky-500"
          >
            {login.isPending ? "登录中…" : "登录"}
          </button>
        </form>
      </div>
    </div>
  );
}
