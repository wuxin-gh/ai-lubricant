import { useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { isAxiosError } from 'axios'
import { Alert, Button, Form, Input, Typography } from 'antd'
import { LockOutlined } from '@ant-design/icons'
import { login } from '../../api/auth'
import { useAuthStore } from '../../store/authStore'
import styles from './Login.module.css'

type LoginErrorPayload = {
  detail?: string
  message?: string
  error?: {
    message?: string
  }
}

const DEFAULT_LOGIN_ERROR = '登录失败，请检查密码后重试'

function pickMessage(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null
}

function extractLoginError(err: unknown): string {
  if (isAxiosError<LoginErrorPayload>(err)) {
    const data = err.response?.data
    const backendMessage =
      pickMessage(data?.detail) ??
      pickMessage(data?.error?.message) ??
      pickMessage(data?.message)

    if (backendMessage) {
      return backendMessage
    }
  }

  return DEFAULT_LOGIN_ERROR
}

interface LoginValues {
  password: string
}

export default function Login() {
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const navigate = useNavigate()
  const setAuth = useAuthStore((state) => state.setAuth)

  const handleSubmit = async (values: LoginValues) => {
    const password = values.password.trim()
    if (!password) {
      setError('请输入管理密码')
      return
    }

    setLoading(true)
    setError('')

    try {
      const { token } = await login(password)
      setAuth(token)
      navigate('/manager')
    } catch (err) {
      setError(extractLoginError(err))
    } finally {
      setLoading(false)
    }
  }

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
          <Typography.Title level={3} style={{ margin: 0, color: 'var(--textH)' }}>
            Model API 管理后台
          </Typography.Title>
          <p className={styles.desc}>输入管理密码以访问配置、渠道与运行状态控制台</p>
        </div>

        <Form<LoginValues>
          layout="vertical"
          onFinish={handleSubmit}
          style={{ display: 'flex', flexDirection: 'column', gap: 16 }}
        >
          <Form.Item
            label="管理密码"
            name="password"
            rules={[{ required: true, message: '请输入管理密码' }]}
            style={{ marginBottom: 0 }}
          >
            <Input.Password
              prefix={<LockOutlined style={{ color: 'var(--text2)' }} />}
              placeholder="请输入管理密码"
              disabled={loading}
              autoFocus
              size="large"
            />
          </Form.Item>

          {error ? (
            <Alert type="error" message={error} showIcon style={{ marginBottom: 0 }} />
          ) : null}

          <Button
            type="primary"
            size="large"
            block
            htmlType="submit"
            loading={loading}
          >
            {loading ? '登录中...' : '进入后台'}
          </Button>
        </Form>
      </div>
    </div>
  )
}
