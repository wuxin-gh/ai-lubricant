import { useMemo } from "react"
import { IconCheck, IconSelector, IconX } from "@tabler/icons-react"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover"
import { cn } from "@/lib/utils"

/**
 * 下拉多选。原生 `<select multiple>` 在弹框里既显示不全也不好用（要按住 Ctrl
 * 才能多选），这里换成 Popover + 勾选列表：触发器显示已选项 chip，面板里点一下
 * 切换单项，重复点取消。
 */
export default function MultiSelect({
  options,
  value,
  onChange,
  placeholder = "请选择",
  emptyHint = "暂无可选项",
  className,
}: {
  options: Array<{ value: string; label?: string; hint?: string }>
  value: string[]
  onChange: (next: string[]) => void
  placeholder?: string
  emptyHint?: string
  className?: string
}) {
  const selectedSet = useMemo(() => new Set(value), [value])
  const labelOf = useMemo(() => {
    const map = new Map<string, string>()
    for (const option of options) map.set(option.value, option.label || option.value)
    return map
  }, [options])

  function toggle(optionValue: string) {
    onChange(selectedSet.has(optionValue) ? value.filter((item) => item !== optionValue) : [...value, optionValue])
  }

  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="outline"
          className={cn("h-auto min-h-9 w-full justify-between gap-2 px-3 py-1.5 font-normal", className)}
        >
          <span className="flex min-w-0 flex-1 flex-wrap items-center gap-1">
            {value.length === 0 ? (
              <span className="text-muted-foreground">{placeholder}</span>
            ) : (
              value.map((item) => (
                <Badge key={item} variant="secondary" className="gap-1 text-[11px]">
                  <span className="truncate">{labelOf.get(item) || item}</span>
                  <IconX
                    className="size-3 shrink-0 opacity-60 hover:opacity-100"
                    onClick={(event) => {
                      event.preventDefault()
                      event.stopPropagation()
                      onChange(value.filter((selected) => selected !== item))
                    }}
                  />
                </Badge>
              ))
            )}
          </span>
          <IconSelector className="size-4 shrink-0 text-muted-foreground" />
        </Button>
      </PopoverTrigger>
      <PopoverContent align="start" className="w-(--radix-popover-trigger-width) p-1">
        <div
          className="max-h-64 overflow-auto overscroll-contain"
          onWheel={(event) => event.stopPropagation()}
          onTouchMove={(event) => event.stopPropagation()}
        >
          {options.length === 0 ? (
            <div className="px-2 py-3 text-xs text-muted-foreground">{emptyHint}</div>
          ) : (
            options.map((option) => {
              const checked = selectedSet.has(option.value)
              return (
                <button
                  key={option.value}
                  type="button"
                  onClick={() => toggle(option.value)}
                  className={cn(
                    "flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-sm hover:bg-muted",
                    checked && "font-medium"
                  )}
                >
                  <span className="flex size-4 shrink-0 items-center justify-center">
                    {checked && <IconCheck className="size-3.5 text-primary" />}
                  </span>
                  <span className="min-w-0 flex-1 truncate">{option.label || option.value}</span>
                  {option.hint && <span className="shrink-0 text-xs text-muted-foreground">{option.hint}</span>}
                </button>
              )
            })
          )}
        </div>
      </PopoverContent>
    </Popover>
  )
}
