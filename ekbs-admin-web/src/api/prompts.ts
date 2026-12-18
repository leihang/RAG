import { http } from './client'

export interface PromptItem {
  key: string
  group: string
  title: string
  description: string
  /** 用途说明：何时调用、占位含义、改动注意 */
  usage: string
  placeholders: string
  bumps_answer_cache: boolean
  body: string
  default_body: string
  overridden: boolean
  updated: boolean
}

export interface PromptListResp {
  items: PromptItem[]
  answer_prompt_revision: string
  count: number
}

export const listPrompts = () => http.get('/admin/prompts') as Promise<PromptListResp>

export const upsertPrompt = (key: string, body: string) =>
  http.put(`/admin/prompts/${encodeURIComponent(key)}`, { body }) as Promise<{
    item: PromptItem
    answer_prompt_revision: string
  }>

export const resetPrompt = (key: string) =>
  http.post(`/admin/prompts/${encodeURIComponent(key)}/reset`) as Promise<{
    item: PromptItem
    answer_prompt_revision: string
  }>
