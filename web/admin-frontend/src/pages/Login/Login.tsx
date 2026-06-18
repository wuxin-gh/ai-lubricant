import { useState, type FormEvent } from 'react';
import { useNavigate } from 'react-router-dom';
import { isAxiosError } from 'axios';
import { login } from '../../api/auth';
import { useAuthStore } from '../../store/authStore';
import styles from './Login.module.css';

type LoginErrorPayload = {
  detail?: string;
  message?: string;
  error?: {
    message?: string;
  };
};

const DEFAULT_LOGIN_ERROR = '登录失败，请检查密码后重试';

function pickMessage(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null;
}

function extractLoginError(err: unknown): string {
  if (isAxiosError<LoginErrorPayload>(err)) {
    const data = err.response?.data;
    const backendMessage =
      pickMessage(data?.detail) ??
      pickMessage(data?.error?.message) ??
      pickMessage(data?.message);

    if (backendMessage) {
      return backendMessage;
    }
  }

  return DEFAULT_LOGIN_ERROR;
}

export default function Login() {
  const [password, setPassword] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const navigate = useNavigate();
  const setAuth = useAuthStore((state) => state.setAuth);

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!password.trim()) {
      setError('请输入管理密码');
      return;
    }

    setLoading(true);
    setError('');

    try {
      const { token } = await login(password);
      setAuth(token);
      navigate('/');
    } catch (err) {
      setError(extractLoginError(err));
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className={styles.loginWrap}>
      <div className={styles.backdrop} aria-hidden="true">
        <span className={styles.orbPrimary} />
        <span className={styles.orbSecondary} />
        <span className={styles.grid} />
      </div>

      <div className={styles.loginBox}>
        <div className={styles.header}>
          <div className={styles.badge}>ADMIN CONSOLE</div>
          <h1 className={styles.title}>Model API 管理后台</h1>
          <p className={styles.desc}>输入管理密码以访问配置、渠道与运行状态控制台</p>
        </div>

        <form className={styles.form} onSubmit={handleSubmit}>
          <label className={styles.field}>
            <span className={styles.fieldLabel}>管理密码</span>
            <div className={styles.inputShell}>
              <span className={styles.inputIcon} aria-hidden="true">
                #
              </span>
              <input
                className={styles.inp}
                type="password"
                placeholder="请输入管理密码"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                disabled={loading}
                autoFocus
              />
            </div>
          </label>

          {error && (
            <div className={styles.err} role="alert" aria-live="polite">
              {error}
            </div>
          )}

          <button className={styles.btn} type="submit" disabled={loading}>
            {loading ? '登录中...' : '进入后台'}
          </button>
        </form>
      </div>
    </div>
  );
}
