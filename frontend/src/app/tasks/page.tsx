import type { Metadata } from "next";
import { TaskHistory } from "@/components/canvas/task-history";

export const metadata: Metadata = { title: "历史任务" };

export default async function TasksPage({ searchParams }: { searchParams: Promise<{ run?: string }> }) {
  const { run } = await searchParams;
  return <TaskHistory initial={typeof run === "string" ? run : ""} />;
}
