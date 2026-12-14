import { create } from "zustand";
import type { ModelProfilesView } from "@/lib/types";

interface Workspace {
  revision: number;
  selectedModels: ModelProfilesView | null;
  sidebarCollapsed: boolean;
  mobileNav: boolean;
  reportRun: string | null;
  activeUpload: string | null;
  autoRefresh: boolean;
  invalidate: () => void;
  updateModels: (models: ModelProfilesView) => void;
  toggleSidebar: () => void;
  setMobileNav: (open: boolean) => void;
  focusRun: (run: string | null) => void;
  focusUpload: (upload: string | null) => void;
  setAutoRefresh: (enabled: boolean) => void;
}

export const useWorkspace = create<Workspace>((set) => ({
  revision: 0,
  selectedModels: null,
  sidebarCollapsed: false,
  mobileNav: false,
  reportRun: null,
  activeUpload: null,
  autoRefresh: false,
  invalidate: () => set((state) => ({ revision: state.revision + 1, selectedModels: null })),
  updateModels: (selectedModels) => set((state) => ({ revision: state.revision + 1, selectedModels })),
  toggleSidebar: () => set((state) => ({ sidebarCollapsed: !state.sidebarCollapsed })),
  setMobileNav: (mobileNav) => set({ mobileNav }),
  focusRun: (reportRun) => set({ reportRun, activeUpload: null }),
  focusUpload: (activeUpload) => set({ activeUpload, reportRun: null }),
  setAutoRefresh: (autoRefresh) => set({ autoRefresh }),
}));
