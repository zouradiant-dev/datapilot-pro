import type { Metadata } from "next";
import type { ReactNode } from "react";
import { AppShell } from "@/components/layout/app-shell";
import "./globals.css";

export const metadata: Metadata = {
  title: { default: "DataPilot Pro · 经营分析工作台", template: "%s · DataPilot Pro" },
  description: "本地 SaaS 经营分析工作台，支持确认指标口径、人工审批和经核验的证据溯源。",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return <html lang="zh-CN"><body><AppShell>{children}</AppShell></body></html>;
}
