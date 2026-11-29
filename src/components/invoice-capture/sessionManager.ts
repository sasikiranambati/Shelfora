import {
  documentPrepApi,
  type PrepSession,
  type PreparedPage,
  type VariantName,
  type Rotation,
} from '../../api/documentPrep';

export interface RetainedPageBlob {
  blob: Blob;
  name: string;
  uploadId: string;
}

export function isSessionExpiredError(err: unknown): boolean {
  if (!err || typeof err !== 'object') return false;
  const status = (err as { status?: number }).status;
  const message = String((err as { message?: string }).message ?? '');
  return status === 404 && !/^Unknown page\.?$/i.test(message.trim());
}

export interface SessionManagerApi {
  createSession: () => Promise<PrepSession>;
  getSession: (sessionId: string) => Promise<PrepSession>;
  deleteSession: (sessionId: string) => Promise<void>;
  addPage: typeof documentPrepApi.addPage;
  updatePage: (
    sessionId: string,
    pageId: string,
    update: { rotation?: Rotation; rotate_by?: -90 | 90 | 180 | 270; selected_variant?: VariantName },
  ) => Promise<PreparedPage>;
}

export class ScanSessionManager {
  private _session: PrepSession | null = null;
  private _creating: Promise<PrepSession> | null = null;
  private _recovering: Promise<{ session: PrepSession; pageIdMap: Map<string, string> }> | null = null;
  private _blobs = new Map<string, RetainedPageBlob>();
  private readonly api: SessionManagerApi;
  private readonly onSessionChange?: (session: PrepSession | null) => void;
  private readonly onSelectedPageChange?: (pageId: string) => void;

  constructor(options: {
    api?: SessionManagerApi;
    onSessionChange?: (session: PrepSession | null) => void;
    onSelectedPageChange?: (pageId: string) => void;
  } = {}) {
    this.api = options.api ?? documentPrepApi;
    this.onSessionChange = options.onSessionChange;
    this.onSelectedPageChange = options.onSelectedPageChange;
  }

  get session(): PrepSession | null {
    return this._session;
  }

  setSession(next: PrepSession | null): void {
    this._session = next;
    this.onSessionChange?.(next);
  }

  retainBlob(pageId: string, entry: RetainedPageBlob): void {
    this._blobs.set(pageId, entry);
  }

  forgetBlob(pageId: string): void {
    this._blobs.delete(pageId);
  }

  clearBlobs(): void {
    this._blobs.clear();
  }

  getRetainedBlob(pageId: string): RetainedPageBlob | undefined {
    return this._blobs.get(pageId);
  }

  private async createFreshSession(): Promise<PrepSession> {
    const created = await this.api.createSession();
    if (!created?.session_id || !created.session_id.trim()) {
      throw new Error('Could not start a scanning session. Please try again.');
    }
    this.setSession(created);
    return created;
  }

  async ensureSession(): Promise<PrepSession> {
    if (this._session?.session_id && this._session.session_id.trim()) {
      return this._session;
    }
    if (this._creating) return this._creating;
    const task = this.createFreshSession().finally(() => {
      if (this._creating === task) this._creating = null;
    });
    this._creating = task;
    return task;
  }

  async recoverSession(
    selectedPageId?: string | null,
  ): Promise<{ session: PrepSession; pageIdMap: Map<string, string> }> {
    if (this._recovering) return this._recovering;
    const prevPages = this._session?.pages ?? [];

    const task = (async () => {
      this._session = null;
      this._creating = null;
      const fresh = await this.createFreshSession();
      const pageIdMap = new Map<string, string>();
      const nextBlobs = new Map<string, RetainedPageBlob>();

      for (const prevPage of prevPages) {
        const retained = this._blobs.get(prevPage.page_id);
        if (!retained) continue;
        const uploaded = await this.api.addPage(fresh.session_id, retained.blob, retained.name, {
          uploadId: retained.uploadId,
        });
        pageIdMap.set(prevPage.page_id, uploaded.page_id);
        nextBlobs.set(uploaded.page_id, retained);
        if (prevPage.manual_rotation || prevPage.selected_variant !== uploaded.selected_variant) {
          await this.api.updatePage(fresh.session_id, uploaded.page_id, {
            rotation: prevPage.manual_rotation,
            selected_variant: prevPage.selected_variant,
          });
        }
      }

      if (nextBlobs.size > 0 || prevPages.length > 0) {
        this._blobs = nextBlobs;
      }
      const latest = await this.api.getSession(fresh.session_id);
      this.setSession(latest);
      if (selectedPageId) {
        const mapped = pageIdMap.get(selectedPageId);
        if (mapped) this.onSelectedPageChange?.(mapped);
      }
      return { session: latest, pageIdMap };
    })().finally(() => {
      if (this._recovering === task) this._recovering = null;
    });

    this._recovering = task;
    return task;
  }

  async runWithRecovery<T>(
    selectedPageId: string | null,
    fn: (sessionId: string, pageIdMap?: Map<string, string>) => Promise<T>,
  ): Promise<T> {
    const active = await this.ensureSession();
    try {
      return await fn(active.session_id);
    } catch (err) {
      if (!isSessionExpiredError(err)) throw err;
      const recovered = await this.recoverSession(selectedPageId);
      return await fn(recovered.session.session_id, recovered.pageIdMap);
    }
  }

  cleanupOnUnmount(hasActiveUploads: boolean): void {
    const s = this._session;
    if (s?.session_id && !s.pages.length && !hasActiveUploads) {
      this._session = null;
      this._creating = null;
      this.api.deleteSession(s.session_id).catch(() => undefined);
    }
  }
}
