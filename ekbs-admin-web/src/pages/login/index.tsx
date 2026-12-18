import { useEffect, useState } from 'react'
import { Alert, Button, Form, Input, message } from 'antd'
import {
  AuditOutlined,
  BookOutlined,
  LockOutlined,
  SafetyCertificateOutlined,
  UserOutlined,
} from '@ant-design/icons'
import { useNavigate, useSearchParams } from 'react-router-dom'
import Brand from '@/components/Brand'
import { useAuth } from '@/hooks/useAuth'
import { useAuthStore } from '@/stores/authStore'

export default function Login() {
  const params = useSearchParams()[0]
  const navigate = useNavigate()
  const { loginWithPassword, isAuthed } = useAuth()
  const [loading, setLoading] = useState(false)
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [localError, setLocalError] = useState('')
  const redirect = params.get('redirect') || '/dashboard'

  useEffect(() => {
    if (isAuthed) navigate(redirect, { replace: true })
  }, [isAuthed, navigate, redirect])

  const onLocalLogin = async () => {
    setLoading(true)
    setLocalError('')
    try {
      const result = await loginWithPassword(username, password)
      if (result.mustChange) {
        message.warning('当前为初始口令，登录后请在右上角修改口令')
      }
      message.success(`已登录：${result.nick ?? result.user_id}`)
      navigate(redirect, { replace: true })
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : String(err))
    } finally {
      setLoading(false)
    }
  }

  return (
    <main className="ekbs-login-page">
      <section className="ekbs-login-story" aria-label="EKBS 产品介绍">
        <Brand inverse />
        <div className="ekbs-login-story-content">
          <span className="ekbs-login-kicker">ENTERPRISE KNOWLEDGE HUB</span>
          <h1>让企业知识，<br />成为可靠的答案。</h1>
          <p className="ekbs-login-lead">
            统一管理企业知识资产，以权限为边界，以出处为依据，让每一次检索和回答都清晰、可信、可追溯。
          </p>
          <div className="ekbs-login-features">
            <div className="ekbs-login-feature">
              <BookOutlined />
              <strong>统一知识资产</strong>
              <span>从文档收录到知识服务</span>
            </div>
            <div className="ekbs-login-feature">
              <SafetyCertificateOutlined />
              <strong>权限贯穿检索</strong>
              <span>组织与密级边界清晰可见</span>
            </div>
            <div className="ekbs-login-feature">
              <AuditOutlined />
              <strong>答案有迹可循</strong>
              <span>引用、审计与质量核验</span>
            </div>
          </div>
        </div>
        <div className="ekbs-login-story-footer">EKBS · ENTERPRISE KNOWLEDGE BASE SYSTEM</div>
      </section>

      <section className="ekbs-login-panel" aria-label="管理台登录">
        <div className="ekbs-login-card">
          <div className="ekbs-login-mobile-brand"><Brand /></div>
          <h2>欢迎回来</h2>
          <span className="ekbs-login-subtitle">登录管理台，继续维护企业知识资产</span>
          <Alert
            className="ekbs-login-notice"
            type="info"
            showIcon
            message="仅限已创建的管理台账号"
            description="钉钉同事不能从这里登录，请继续在钉钉中提问。"
          />
          {localError ? (
            <Alert className="ekbs-login-error" type="error" showIcon message="登录失败" description={localError} />
          ) : null}
          <Form className="ekbs-login-form" layout="vertical" onFinish={() => void onLocalLogin()}>
            <Form.Item label="登录名">
              <Input
                size="large"
                prefix={<UserOutlined />}
                value={username}
                autoComplete="username"
                placeholder="请输入管理台登录名"
                onChange={(e) => setUsername(e.target.value)}
              />
            </Form.Item>
            <Form.Item label="口令">
              <Input.Password
                size="large"
                prefix={<LockOutlined />}
                value={password}
                autoComplete="current-password"
                placeholder="请输入登录口令"
                onChange={(e) => setPassword(e.target.value)}
              />
            </Form.Item>
            <Button
              className="ekbs-login-submit"
              block
              type="primary"
              size="large"
              htmlType="submit"
              loading={loading}
              disabled={!username || !password}
            >
              进入管理台
            </Button>
          </Form>
          <p className="ekbs-login-help">还没有账号？请联系已有管理员在「管理台账号」中新建用户。</p>
          <div className="ekbs-login-session">
            <span>退出登录会清空本地会话快照</span>
            <Button
              type="link"
              size="small"
              onClick={() => {
                useAuthStore.getState().clear()
                message.success('已清空本地会话')
              }}
            >
              清空本地会话
            </Button>
          </div>
        </div>
      </section>
    </main>
  )
}
