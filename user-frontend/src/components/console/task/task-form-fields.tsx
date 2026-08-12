/**
 * 任务 / Review 弹框共享的表单字段组件。
 *
 * 从 auto-review-dialog.tsx 提取，避免在多个弹框里复制粘贴 Popover+Command 搜索下拉、
 * Hint tooltip、限额数字输入这三套样板。
 */
import { IconChevronDown, IconHelpCircle } from "@tabler/icons-react"

import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover"
import { Command, CommandEmpty, CommandGroup, CommandInput, CommandItem, CommandList } from "@/components/ui/command"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import { useState } from "react"

/** "?" tooltip — 把行内提示文字换成按需展开的问号。 */
export function Hint({ label }: { label: string }) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <button type="button" className="text-muted-foreground hover:text-foreground">
          <IconHelpCircle className="size-4" />
        </button>
      </TooltipTrigger>
      <TooltipContent className="max-w-xs">{label}</TooltipContent>
    </Tooltip>
  )
}

/** 单个限额数字输入；留空 = 不限制。 */
export function NumberField({ label, value, onChange, hint, placeholder }: {
  label: string
  value: string
  onChange: (value: string) => void
  hint?: string
  placeholder?: string
}) {
  return (
    <div className="grid gap-1.5">
      <Label className="text-xs">{label}</Label>
      <Input type="number" min={0} value={value} placeholder={placeholder}
        onChange={(event) => onChange(event.target.value)} />
      {hint && <p className="text-[11px] text-muted-foreground">{hint}</p>}
    </div>
  )
}

export interface SearchSelectOption {
  value: string
  label: string
  /** 可选项副说明（如 masked key / model id），渲染在主标签下方。 */
  hint?: string
  disabled?: boolean
}

/**
 * 可搜索的单选下拉。用 Popover + Command 实现：内置按 label/hint 过滤，
 * 触发器宽满父容器。用于候选可能很多的字段（父 API Key、模型等）。
 *
 * 值为 ``__inherit__`` 时展示 ``inheritLabel`` 条目（如"继承父级"）；不传则不显示。
 */
export function SearchSelect({
  value,
  onChange,
  options,
  placeholder,
  emptyHint,
  inheritLabel,
}: {
  value: string
  onChange: (value: string) => void
  options: SearchSelectOption[]
  placeholder: string
  emptyHint: string
  /** 值为 "__inherit__" 时展示的"继承"条目文案；为空串时不显示该条目。 */
  inheritLabel?: string
}) {
  const [open, setOpen] = useState(false)
  const selected = options.find((item) => item.value === value && !item.disabled)
  const triggerLabel = value === "__inherit__" && inheritLabel
    ? inheritLabel
    : (selected ? selected.label : "")
  return (
    <Popover open={open} onOpenChange={setOpen} modal>
      <PopoverTrigger asChild>
        <button
          type="button"
          role="combobox"
          aria-expanded={open}
          className="flex h-9 w-full items-center justify-between gap-2 rounded-md border bg-background px-3 py-2 text-left text-sm hover:bg-muted/40"
        >
          <span className="min-w-0 flex-1 truncate">
            {triggerLabel || <span className="text-muted-foreground">{placeholder}</span>}
          </span>
          <IconChevronDown className="size-4 shrink-0 text-muted-foreground" />
        </button>
      </PopoverTrigger>
      <PopoverContent className="w-[var(--radix-popover-trigger-width)] p-0" align="start">
        <Command>
          <CommandInput placeholder={placeholder} className="h-9" />
          <CommandList className="max-h-64">
            <CommandEmpty>{emptyHint}</CommandEmpty>
            {inheritLabel && (
              <CommandGroup>
                <CommandItem
                  value={`__inherit__ ${inheritLabel}`}
                  onSelect={() => { onChange("__inherit__"); setOpen(false) }}
                >
                  <span className="text-muted-foreground">{inheritLabel}</span>
                </CommandItem>
              </CommandGroup>
            )}
            <CommandGroup>
              {options.map((option) => (
                <CommandItem
                  key={option.value}
                  value={`${option.label} ${option.hint || ""} ${option.value}`}
                  disabled={option.disabled}
                  onSelect={() => { if (!option.disabled) { onChange(option.value); setOpen(false) } }}
                >
                  <span className="min-w-0 flex-1 truncate">{option.label}</span>
                  {option.hint && <span className="shrink-0 text-xs text-muted-foreground">{option.hint}</span>}
                  {value === option.value && <span className="shrink-0 text-xs text-primary">✓</span>}
                </CommandItem>
              ))}
            </CommandGroup>
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  )
}
