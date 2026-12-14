"use client";

import * as Tabs from "@radix-ui/react-tabs";
import { Slot } from "@radix-ui/react-slot";
import { cva, type VariantProps } from "class-variance-authority";
import { clsx, type ClassValue } from "clsx";
import { AlertTriangle, Ban, ClipboardCheck, LoaderCircle, ShieldAlert, ShieldCheck } from "lucide-react";
import type { ButtonHTMLAttributes, ComponentProps, ReactNode } from "react";
import { twMerge } from "tailwind-merge";

export const cn = (...values: ClassValue[]) => twMerge(clsx(values));

const button = cva("inline-flex shrink-0 items-center justify-center gap-2 rounded-lg font-medium transition-colors disabled:pointer-events-none disabled:opacity-50 [&_svg]:size-4", {
  variants: {
    variant: {
      primary: "bg-primary text-primary-foreground hover:bg-primary/90",
      outline: "border border-border bg-white text-slate-700 hover:bg-secondary",
      ghost: "text-slate-600 hover:bg-sidebar-accent hover:text-foreground",
      danger: "border border-rose-200 bg-white text-rose-700 hover:bg-rose-50",
    },
    size: { default: "min-h-9 px-3.5 text-sm", sm: "min-h-8 px-2.5 text-xs", icon: "size-9" },
  },
  defaultVariants: { variant: "outline", size: "default" },
});

export function Button({ variant, size, className, asChild, type = "button", ...props }: ButtonHTMLAttributes<HTMLButtonElement> & VariantProps<typeof button> & { asChild?: boolean }) {
  const Component = asChild ? Slot : "button";
  return <Component className={cn(button({ variant, size }), className)} {...(!asChild && { type })} {...props} />;
}

export const TabsRoot = Tabs.Root;
export const TabsPanel = Tabs.Content;

export function TabsBar({ className, ...props }: ComponentProps<typeof Tabs.List>) {
  return <Tabs.List className={cn("inline-flex max-w-full flex-wrap items-center gap-1 rounded-lg bg-secondary p-1", className)} {...props} />;
}

export function Tab({ className, ...props }: ComponentProps<typeof Tabs.Trigger>) {
  return <Tabs.Trigger className={cn("inline-flex min-h-8 items-center justify-center gap-1.5 rounded-md px-3 text-xs font-medium text-muted-foreground hover:text-foreground data-[state=active]:bg-white data-[state=active]:text-accent-foreground data-[state=active]:shadow-sm [&_svg]:size-4", className)} {...props} />;
}

const statuses = {
  completed: ["已完成", "border-emerald-200 bg-emerald-50 text-emerald-700", ShieldCheck],
  awaiting_review: ["待人工审批", "border-amber-300 bg-amber-50 text-amber-800", ClipboardCheck],
  pending: ["排队中", "border-blue-200 bg-blue-50 text-blue-700", LoaderCircle],
  running: ["执行中", "border-blue-200 bg-blue-50 text-blue-700", LoaderCircle],
  partial: ["部分完成", "border-orange-200 bg-orange-50 text-orange-800", AlertTriangle],
  unavailable: ["数据不足", "border-orange-200 bg-orange-50 text-orange-800", AlertTriangle],
  paused: ["已暂停", "border-orange-200 bg-orange-50 text-orange-800", AlertTriangle],
  blocked: ["已阻断", "border-rose-300 bg-rose-50 text-rose-700", ShieldAlert],
  failed: ["失败", "border-rose-300 bg-rose-50 text-rose-700", ShieldAlert],
  RECOVERY_UNCERTAIN: ["需人工对账", "border-rose-300 bg-rose-50 text-rose-700", ShieldAlert],
  cancelled: ["已取消", "border-slate-200 bg-slate-100 text-slate-600", Ban],
  expired: ["已失效", "border-slate-200 bg-slate-100 text-slate-600", Ban],
} as const;

export function Status({ status, empty = "尚未判定" }: { status?: string | null; empty?: string }) {
  const known = status && Object.hasOwn(statuses, status) ? statuses[status as keyof typeof statuses] : null;
  const Icon = known?.[2];
  return <span className={cn("inline-flex max-w-full items-center gap-1 rounded-full border px-2 py-0.5 text-xs font-medium break-all", known?.[1] ?? "border-border bg-secondary text-muted-foreground")}>
    {Icon && <Icon aria-hidden className={cn("size-3 shrink-0", (status === "running" || status === "pending") && "motion-safe:animate-pulse")} />}
    {known?.[0] ?? status ?? empty}
  </span>;
}

export function Notice({ children, tone = "neutral" }: { children: ReactNode; tone?: "neutral" | "warning" | "error" }) {
  return <div role={tone === "error" ? "alert" : "status"} className={cn("rounded-lg border px-3 py-2.5 text-sm leading-relaxed break-words", {
    neutral: "border-border bg-secondary text-slate-700",
    warning: "border-amber-200 bg-amber-50 text-amber-900",
    error: "border-rose-200 bg-rose-50 text-rose-800",
  }[tone])}>{children}</div>;
}

export function Checkbox({ children, ...props }: Omit<ComponentProps<"input">, "type" | "children"> & { children: ReactNode }) {
  return <label className="flex cursor-pointer items-start gap-2 text-sm leading-snug text-slate-700">
    <input {...props} type="checkbox" className="mt-0.5 size-4 shrink-0 accent-primary" />
    <span>{children}</span>
  </label>;
}

export function PageTitle({ title, description }: { title: string; description: string }) {
  return <header className="mb-7 space-y-2">
    <h1 className="text-2xl font-semibold tracking-tight sm:text-3xl">{title}</h1>
    <p className="text-muted-foreground">{description}</p>
  </header>;
}
