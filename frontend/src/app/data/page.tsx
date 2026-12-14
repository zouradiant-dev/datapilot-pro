import type { Metadata } from "next";
import { DataCenter } from "@/components/data/data-center";

export const metadata: Metadata = { title: "数据与口径" };

export default async function DataPage({ searchParams }: { searchParams: Promise<{ tab?: string }> }) {
  const { tab } = await searchParams;
  return <DataCenter initial={tab === "policy" || tab === "manual" ? tab : "uploads"} />;
}
