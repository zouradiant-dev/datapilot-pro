import { z } from "zod";
import type { components } from "./api-schema";

export type DTO<Name extends keyof components["schemas"]> = components["schemas"][Name];
export type Health = DTO<"HealthView">;
export type ModelProfileView = DTO<"ModelProfileView">;
export type ModelProfilesView = DTO<"ModelProfilesView">;
export type ModelProfileSelect = DTO<"ModelProfileSelect">;
export type Dataset = DTO<"DatasetView">;
export type DatasetPage = DTO<"DatasetViews">;
export type Corpus = DTO<"CorpusView">;
export type Upload = DTO<"UploadView">;
export type Task = DTO<"TaskView">;
export type Report = DTO<"ReportView">;
export type Metric = DTO<"MetricVersion">;
export type MetricId = Metric["metric_id"];
export type MetricRequest = DTO<"MetricRequest">;
export type Fact = DTO<"MetricFact">;
export type Message = DTO<"MessageView">;
export type SemanticDraft = DTO<"SemanticDraft">;
export type EntityMapping = DTO<"EntityMapping">;

const profileId = z.string().regex(/^[a-z0-9][a-z0-9_-]{0,47}$/);
const modelProfileSchema = z.strictObject({
  id: profileId,
  label: z.string().min(1).max(64),
  llm_mode: z.enum(["fake", "live"]),
  model_provider: z.enum(["openai_compatible", "deepseek"]),
  model: z.string().max(128),
  endpoint_host: z.string().max(260).regex(/^(?:[^\s/?#@\\:]+|\[[a-f0-9:.]+\])?(?::\d{1,5})?$/i),
  configured: z.boolean(),
  active: z.boolean(),
  description: z.string().max(160),
  billing_notice: z.string(),
});

export const modelProfilesSchema = z.strictObject({
  active_profile_id: profileId,
  profiles: z.array(modelProfileSchema).min(1),
  profiles_file_name: z.literal("model_profiles.json"),
}).refine(({ active_profile_id, profiles }) =>
  new Set(profiles.map((profile) => profile.id)).size === profiles.length &&
  profiles.filter((profile) => profile.active).length === 1 &&
  profiles.some((profile) => profile.id === active_profile_id && profile.active && profile.configured),
);

export const modelProfileSelectSchema = z.strictObject({ profile_id: profileId, confirmed: z.boolean() });

export const datasetPath = (dataset: Dataset) =>
  `/datasets/${dataset.schema.dataset_id}/versions/${dataset.schema.version}`;

export const datasetKey = (dataset: Dataset) =>
  `${dataset.schema.dataset_id}:${dataset.schema.version}`;
