"use client";

import * as Dialog from "@radix-ui/react-dialog";
import type { ReactNode } from "react";
import { Toaster } from "sonner";
import { useWorkspace } from "@/store/workspace-store";
import { ModeBanner } from "./mode-banner";
import { Sidebar } from "./sidebar";

export function AppShell({ children }: { children: ReactNode }) {
  const mobileNav = useWorkspace((state) => state.mobileNav);
  const setMobileNav = useWorkspace((state) => state.setMobileNav);
  return <div className="flex h-dvh min-w-0 flex-col overflow-hidden">
    <ModeBanner />
    <div className="flex min-h-0 min-w-0 flex-1">
      <Sidebar />
      <Dialog.Root open={mobileNav} onOpenChange={setMobileNav}>
        <Dialog.Portal>
          <Dialog.Overlay className="fixed inset-0 z-30 bg-slate-950/20" />
          <Dialog.Content className="fixed inset-y-0 left-0 z-40 outline-none" aria-describedby={undefined}>
            <Dialog.Title className="sr-only">工作台导航</Dialog.Title>
            <Sidebar mobile />
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>
      <main className="min-w-0 flex-1 overflow-auto">{children}</main>
    </div>
    <Toaster position="bottom-right" closeButton richColors theme="light" />
  </div>;
}
