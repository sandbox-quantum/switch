import type {
  TemplateCreateInput,
  TemplateDeleteResult,
  TemplateDetail,
  TemplateFilter,
  TemplateSummary,
  TemplateUpdateInput,
  TemplateValidation,
} from '../contracts/templates';
import type { ChatsClientDeps } from './chats-client';

const templatePath = (id: string) => `/templates/${encodeURIComponent(id)}`;

/** The workspace's saved templates: finding, reading, saving and checking them. Running one is `createTemplatesClient`'s. */
export class TemplateLibraryClient {
  constructor(private readonly deps: Pick<ChatsClientDeps, 'call'>) {}

  private async json<T>(
    path: string,
    request: { method?: string; body?: unknown } = {}
  ): Promise<T> {
    return (await this.deps.call(path, request)).json() as Promise<T>;
  }

  /** The templates the person may see, narrowed on the server. */
  async list(filter: TemplateFilter): Promise<TemplateSummary[]> {
    const params = new URLSearchParams();
    const q = filter.q?.trim();
    if (q) params.set('q', q);
    if (filter.kind) params.set('kind', filter.kind);
    if (filter.owner_id) params.set('owner_id', filter.owner_id);
    const query = params.toString();
    return this.json(`/templates${query ? `?${query}` : ''}`);
  }

  async get(id: string): Promise<TemplateDetail> {
    return this.json(templatePath(id));
  }

  async create(input: TemplateCreateInput): Promise<TemplateDetail> {
    return this.json('/templates', { method: 'POST', body: input });
  }

  async update(id: string, input: TemplateUpdateInput): Promise<TemplateDetail> {
    return this.json(templatePath(id), { method: 'PATCH', body: input });
  }

  async delete(id: string): Promise<TemplateDeleteResult> {
    return this.json(templatePath(id), { method: 'DELETE' });
  }

  /** The stored document exactly as uploaded, a byte order mark included, for download and copy. */
  async content(id: string): Promise<string> {
    const response = await this.deps.call(`${templatePath(id)}/content`, {});
    return new TextDecoder('utf-8', { ignoreBOM: true }).decode(await response.arrayBuffer());
  }

  /**
   * Checks a document without storing it. Mostly advisory, but `blocked` is
   * not: the server refuses to store a document that is not YAML at all.
   */
  async validate(content: string): Promise<TemplateValidation> {
    return this.json('/templates/validate', { method: 'POST', body: { content } });
  }
}
