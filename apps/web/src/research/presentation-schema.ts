import {z} from "zod";

const text=z.string().trim().min(1);
export const summaryProps=z.object({title:text.max(200),description:text.max(3000)});
export const comparisonProps=z.object({
  caption:text.max(200),columns:z.array(text.max(120)).min(2).max(8),
  rows:z.array(z.array(z.string().max(700)).min(2).max(8)).min(1).max(40),
});
export const sourceProps=z.object({items:z.array(z.object({title:text.max(200),url:text.max(2048)})).min(1).max(12)});
export const presentationInput=z.object({
  summary:summaryProps.optional(),comparison:comparisonProps.optional(),
  sources:z.array(text.max(2048)).min(1).max(12).optional(),
}).strict();
