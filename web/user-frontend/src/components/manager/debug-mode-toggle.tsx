/**
 * 全局调试 / 生产模式切换（manager 顶部 header 用，图标按钮 + tooltip）。
 *
 * 控制后端主配置的 system.debug：开启后服务端不截断上游响应体，并对
 * 403 / 路由错误多打诊断日志（见 config.system_debug_enabled）。是一个
 * 服务端可观测性开关，与具体页面无关，故放在所有 /manager 页面共享的
 * 顶部 header，与主题切换并列。
 *
 * 切换时先拉最新配置再合并 PUT，避免覆盖其他字段。
 */
import { useEffect, useState } from 'react'
import { Bug } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { toast } from 'sonner'
import { getMainConfig, updateMainConfig } from '@/@admin-port/api/dashboard'
import type { MainConfig } from '@/@admin-port/types/admin'

export function DebugModeToggle() {
  const [debug, setDebug] = useState(false)
  const [loading, setLoading] = useState(true)
  const [pending, setPending] = useState(false)

  useEffect(() => {
    let cancelled = false
    getMainConfig()
      .then((data: MainConfig) => {
        if (!cancelled) setDebug(Boolean(data?.system?.debug))
      })
      .catch(() => {})
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [])

  const toggle = async () => {
    const next = !debug
    setPending(true)
    try {
      const fresh = await getMainConfig()
      const patch = { ...fresh, system: { ...fresh.system, debug: next } } as Record<string, unknown>
      await updateMainConfig(patch)
      setDebug(next)
      toast.success(`已切换至${next ? '调试' : '生产'}模式`)
    } catch (err) {
      toast.error(err instanceof Error ? err.message : '切换失败')
    } finally {
      setPending(false)
    }
  }

  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          variant={debug ? 'default' : 'outline'}
          size="icon-sm"
          disabled={loading || pending}
          onClick={() => void toggle()}
          className={debug ? 'bg-yellow-500 text-black hover:bg-yellow-500/90' : undefined}
        >
          <Bug className="h-[1.2rem] w-[1.2rem]" />
          <span className="sr-only">{debug ? '调试模式' : '生产模式'}</span>
        </Button>
      </TooltipTrigger>
      <TooltipContent>
        {debug
          ? '当前为调试模式（服务端记录完整响应体、额外诊断日志），点击切回生产模式'
          : '当前为生产模式，点击切换调试模式（服务端记录完整响应体、额外诊断日志）'}
      </TooltipContent>
    </Tooltip>
  )
}
