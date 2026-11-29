/**
 * Invoice capture & preparation workflow: pure helpers (rotation math, page reordering,
 * outline overlay geometry, quality labels, camera error messages, photo validation) and the
 * API client's request shapes.
 */
import { describe, it, expect, vi, afterEach } from 'vitest';
import {
  WORKFLOW_STEPS,
  cameraErrorMessage,
  describeCorrections,
  gradeInfo,
  moveItem,
  normalizeRotation,
  outlinePoints,
  validatePhotoFile,
  workflowStepIndex,
} from '../components/invoice-capture/prepHelpers';
import { documentPrepApi, fetchBlob, pageImageUrl, type PreparedPage, type PrepSession } from '../api/documentPrep';
import { ScanSessionManager, isSessionExpiredError } from '../components/invoice-capture/sessionManager';
import { ApiError, DEFAULT_UPLOAD_TIMEOUT_MS, resolveApiUrl, uploadWithProgress } from '../api/client';

afterEach(() => vi.unstubAllGlobals());

describe('workflow steps', () => {
  it('lists the eight stages in order', () => {
    expect(WORKFLOW_STEPS).toHaveLength(8);
    expect(WORKFLOW_STEPS[0]).toMatch(/Capture/);
    expect(WORKFLOW_STEPS[7]).toBe('Results');
  });
  it('maps phases to the highlighted step', () => {
    expect(workflowStepIndex('capture')).toBe(0);
    expect(workflowStepIndex('processing')).toBe(1);
    expect(workflowStepIndex('review')).toBe(4);
    expect(workflowStepIndex('pdf')).toBe(5);
    expect(workflowStepIndex('ocr')).toBe(6);
    expect(workflowStepIndex('done')).toBe(7);
  });
});

describe('rotation and ordering', () => {
  it('normalises any multiple of 90 into 0..270', () => {
    expect(normalizeRotation(-90)).toBe(270);
    expect(normalizeRotation(450)).toBe(90);
    expect(normalizeRotation(360)).toBe(0);
    expect(normalizeRotation(180)).toBe(180);
  });
  it('moves pages without losing any', () => {
    expect(moveItem(['a', 'b', 'c'], 2, 0)).toEqual(['c', 'a', 'b']);
    expect(moveItem(['a', 'b', 'c'], 0, 5)).toEqual(['b', 'c', 'a']);
    expect(moveItem(['a', 'b', 'c'], 9, 0)).toEqual(['a', 'b', 'c']);
  });
});

describe('page outline overlay', () => {
  const quad = [[10, 20], [90, 20], [90, 180], [10, 180]];
  it('uses the image frame when not rotated', () => {
    expect(outlinePoints(quad, [100, 200], 0)).toEqual({
      points: '10.0,20.0 90.0,20.0 90.0,180.0 10.0,180.0',
      viewBox: '0 0 100 200',
    });
  });
  it('follows a clockwise manual rotation', () => {
    const r = outlinePoints([[10, 20], [0, 0], [0, 0], [0, 0]], [100, 200], 90)!;
    expect(r.viewBox).toBe('0 0 200 100');
    expect(r.points.startsWith('180.0,10.0')).toBe(true); // (x,y) -> (h - y, x)
  });
  it('returns nothing without a detected outline', () => {
    expect(outlinePoints(null, [100, 200], 0)).toBeNull();
  });
});

describe('quality labels and messages', () => {
  it('labels every grade in plain words', () => {
    expect(gradeInfo('EXCELLENT').label).toBe('Excellent');
    expect(gradeInfo('NEEDS_ENHANCEMENT').label).toBe('Needs fixing');
    expect(gradeInfo('UNREADABLE').tone).toBe('bad');
    expect(gradeInfo('SOMETHING_ELSE').label).toBe('Unknown');
  });
  it('explains camera failures with an alternative', () => {
    expect(cameraErrorMessage({ name: 'NotAllowedError' })).toMatch(/permission/i);
    expect(cameraErrorMessage({ name: 'NotFoundError' })).toMatch(/No camera/);
    expect(cameraErrorMessage({ name: 'NotReadableError' })).toMatch(/busy/);
    expect(cameraErrorMessage({ name: 'NotSupportedError' })).toMatch(/not available here/);
    expect(cameraErrorMessage(new Error('x'))).toMatch(/Choose photos/);
  });
  it('validates photos before upload', () => {
    expect(validatePhotoFile({ name: 'a.jpg', type: 'image/jpeg', size: 1000 })).toBeNull();
    expect(validatePhotoFile({ name: 'a.heic', type: 'image/heic', size: 1000 })).toBeNull();
    expect(validatePhotoFile({ name: 'IMG_0001.HEIF', type: '', size: 1000 })).toBeNull();
    expect(validatePhotoFile({ name: 'a.pdf', type: 'application/pdf', size: 1000 })).toMatch(/PDF/);
    expect(validatePhotoFile({ name: 'a.jpg', type: 'image/jpeg', size: 0 })).toMatch(/empty/);
    expect(validatePhotoFile({ name: 'a.jpg', type: 'image/jpeg', size: 30 * 1024 * 1024 })).toMatch(/25 MB/);
    expect(validatePhotoFile({ name: 'a.exe', type: 'application/octet-stream', size: 10 })).toMatch(/not a photo/);
  });
});

describe('describeCorrections', () => {
  const page = {
    auto_rotation_cw: 180,
    manual_rotation: 90,
    orientation: { confidence: 0.92, deskew_applied: true, skew_deg: -3.96 },
    document: { perspective_corrected: true },
    enhancement: { applied: true, steps: [{ name: 'grayscale' }, { name: 'illumination_correction' }, { name: 'upscale' }] },
  } as unknown as PreparedPage;
  it('describes every applied correction for the shop owner', () => {
    const lines = describeCorrections(page);
    expect(lines[0]).toBe('Page was turned upside down (180°) automatically (92% sure).');
    expect(lines).toContain('Straightened a 4.0° tilt.');
    expect(lines).toContain('Corrected the camera angle and removed the background.');
    expect(lines).toContain('Enhanced: evened out shadows and lighting, enlarged small text.');
    expect(lines).toContain('You turned the page right (90°).');
  });
});

describe('documentPrepApi', () => {
  it('sends manual rotation and version choice as PATCH JSON', async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ page_id: 'p' }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }));
    vi.stubGlobal('fetch', fetchMock);
    await documentPrepApi.updatePage('s1', 'p1', { rotate_by: -90 });
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toMatch(/\/api\/v1\/document-prep\/sessions\/s1\/pages\/p1$/);
    expect(init.method).toBe('PATCH');
    expect(JSON.parse(String(init.body))).toEqual({ rotate_by: -90 });
  });
  it('requests extraction of processed or original pages', async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ extraction: {}, preparation: {} }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }));
    vi.stubGlobal('fetch', fetchMock);
    await documentPrepApi.extract('s1', 'original');
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toMatch(/sessions\/s1\/extract$/);
    expect(JSON.parse(String(init.body))).toEqual({ source: 'original' });
  });
  it('builds image URLs for a version and size', () => {
    expect(pageImageUrl({ image_url: '/x/image' }, 'enhanced', 'thumb')).toBe('/x/image?variant=enhanced&size=thumb');
  });
  it('sends X-Upload-Id header on addPage when uploadId is provided without altering URL', async () => {
    const sentHeaders: Record<string, string> = {};
    let openedUrl = '';
    class MockXHR {
      upload: Record<string, unknown> = {};
      status = 201;
      statusText = 'Created';
      responseText = JSON.stringify({ page_id: 'p1' });
      onload: (() => void) | null = null;
      open(_method: string, url: string) { openedUrl = url; }
      setRequestHeader(k: string, v: string) { sentHeaders[k] = v; }
      getResponseHeader() { return 'application/json'; }
      send() { this.onload?.(); }
    }
    vi.stubGlobal('XMLHttpRequest', MockXHR as any);
    await documentPrepApi.addPage('s1', new Blob(['x']), 'p.jpg', { uploadId: 'u-123' });
    expect(openedUrl).toMatch(/\/api\/v1\/document-prep\/sessions\/s1\/pages$/);
    expect(sentHeaders['X-Upload-Id']).toBe('u-123');
  });
});

function makePage(id: string, rotation: 0 | 90 | 180 | 270 = 0, variant: 'original' | 'corrected' | 'enhanced' | 'binarized' = 'enhanced'): PreparedPage {
  return {
    page_id: id,
    index: 0,
    filename: `${id}.jpg`,
    variants: [{ name: 'original', label: 'Original' }, { name: 'enhanced', label: 'Enhanced' }],
    recommended_variant: 'enhanced',
    selected_variant: variant,
    manual_rotation: rotation,
    auto_rotation_cw: 0,
    orientation: { auto_rotation_cw: 0, detected_rotation_cw: 0, confidence: 1, method: 'none', skew_deg: 0, deskew_applied: false, needs_confirmation: false, notes: [] },
    document: { found: true, perspective_corrected: true, quad: null, reasons: [], image_size: [100, 100] },
    quality_before: { grade: 'GOOD', score: 85, retake_recommended: false, summary: 'Good', metrics: {}, issues: [] },
    quality_after: { grade: 'EXCELLENT', score: 92, retake_recommended: false, summary: 'Excellent', metrics: {}, issues: [] },
    enhancement: { applied: true },
    selection: { method: 'auto', chosen: 'enhanced' },
    steps: [],
    warnings: [],
    retake_recommended: false,
    needs_confirmation: false,
    needs_user_choice: false,
    timings_ms: {},
    image_url: `/api/v1/document-prep/sessions/s/pages/${id}/image`,
    original_url: `/api/v1/document-prep/sessions/s/pages/${id}/original`,
  };
}

function makeSession(sid: string, pages: PreparedPage[] = []): PrepSession {
  return {
    session_id: sid,
    pages,
    page_count: pages.length,
    limits: { max_pages: 10, max_upload_mb: 25, accepted_types: ['image/jpeg'] },
  };
}

describe('ScanSessionManager lifecycle & auto-recovery', () => {
  it('deduplicates concurrent ensureSession calls and rejects empty session_id responses', async () => {
    let calls = 0;
    const api = {
      createSession: vi.fn(async () => {
        calls += 1;
        return makeSession('sess-1');
      }),
      getSession: vi.fn(async (sid: string) => makeSession(sid)),
      deleteSession: vi.fn(async () => undefined),
      addPage: vi.fn(),
      updatePage: vi.fn(),
    } as any;
    const mgr = new ScanSessionManager({ api });
    const [a, b] = await Promise.all([mgr.ensureSession(), mgr.ensureSession()]);
    expect(calls).toBe(1);
    expect(a.session_id).toBe('sess-1');
    expect(b.session_id).toBe('sess-1');

    const badMgr = new ScanSessionManager({
      api: { ...api, createSession: vi.fn(async () => makeSession('')) },
    });
    await expect(badMgr.ensureSession()).rejects.toThrow(/Could not start a scanning session/);
  });

  it('automatically recovers from 404 expired session while preserving prior photos and edits', async () => {
    let sessionSeq = 0;
    let expired = false;
    const serverPages = new Map<string, PreparedPage[]>();
    const selectedChanges: unknown[] = [];

    const api = {
      createSession: vi.fn(async () => {
        sessionSeq += 1;
        const sid = `sess-${sessionSeq}`;
        serverPages.set(sid, []);
        return makeSession(sid, []);
      }),
      getSession: vi.fn(async (sid: string) => {
        if (expired && sid === 'sess-1') {
          throw new ApiError('This scanning session has expired or does not exist. Please start again.', 404);
        }
        return makeSession(sid, serverPages.get(sid) ?? []);
      }),
      deleteSession: vi.fn(async () => undefined),
      addPage: vi.fn(async (sid: string, _blob: Blob, filename: string) => {
        if (expired && sid === 'sess-1') {
          throw new ApiError('This scanning session has expired or does not exist. Please start again.', 404);
        }
        const pages = serverPages.get(sid)!;
        const page = makePage(`${sid}-p${pages.length + 1}`);
        page.filename = filename;
        pages.push(page);
        return page;
      }),
      updatePage: vi.fn(async (sid: string, pageId: string, patch: any) => {
        const page = serverPages.get(sid)!.find((p) => p.page_id === pageId)!;
        if (patch.rotation !== undefined) page.manual_rotation = patch.rotation;
        if (patch.selected_variant !== undefined) page.selected_variant = patch.selected_variant;
        return page;
      }),
    } as any;

    const mgr = new ScanSessionManager({
      api,
      onSelectedPageChange: (pid) => selectedChanges.push(pid),
    });

    // 1. Initial session & upload Page 1 with manual rotation 90 and original variant
    const s1 = await mgr.ensureSession();
    const p1 = await api.addPage(s1.session_id, new Blob(['p1']), 'p1.jpg', { uploadId: 'u1' });
    p1.manual_rotation = 90;
    p1.selected_variant = 'original';
    mgr.retainBlob(p1.page_id, { blob: new Blob(['p1']), name: 'p1.jpg', uploadId: 'u1' });
    mgr.setSession(await api.getSession(s1.session_id));

    // 2. Session expires on server; user tries to extract/add a page
    expired = true;
    const extractedSid = await mgr.runWithRecovery(p1.page_id, async (sid) => {
      const s = await api.getSession(sid);
      expect(s.pages).toHaveLength(1);
      expect(s.pages[0].manual_rotation).toBe(90);
      expect(s.pages[0].selected_variant).toBe('original');
      return sid;
    });

    expect(extractedSid).toBe('sess-2');
    expect(mgr.session?.session_id).toBe('sess-2');
    expect(selectedChanges).toEqual(['sess-2-p1']);
  });

  it('distinguishes expired session 404 from Unknown page 404 and propagates non-404 errors', async () => {
    expect(isSessionExpiredError(new ApiError('This scanning session has expired or does not exist. Please start again.', 404))).toBe(true);
    expect(isSessionExpiredError(new ApiError('Unknown page.', 404))).toBe(false);
    expect(isSessionExpiredError(new ApiError('Server error', 500))).toBe(false);

    const api = {
      createSession: vi.fn(async () => makeSession('sess-1')),
      getSession: vi.fn(),
      deleteSession: vi.fn(async () => undefined),
      addPage: vi.fn(),
      updatePage: vi.fn(),
    } as any;
    const mgr = new ScanSessionManager({ api });
    await expect(
      mgr.runWithRecovery(null, async () => {
        throw new ApiError('Unauthorized', 401);
      }),
    ).rejects.toThrow(/Unauthorized/);
    expect(api.createSession).toHaveBeenCalledTimes(1);
  });
});

describe('cross-origin URL resolution, HTML guard, and XHR timeouts', () => {
  it('resolves relative API endpoints against configured backend origin and leaves absolute URLs unchanged', () => {
    expect(resolveApiUrl('/api/v1/invoices/extract')).toMatch(/^https?:\/\/.+\/api\/v1\/invoices\/extract$/);
    expect(resolveApiUrl('/api/v1/invoices/confirm')).toMatch(/^https?:\/\/.+\/api\/v1\/invoices\/confirm$/);
    expect(resolveApiUrl('/api/v1/voice/upload-audio')).toMatch(/^https?:\/\/.+\/api\/v1\/voice\/upload-audio$/);
    expect(resolveApiUrl('https://api.example.com/custom')).toBe('https://api.example.com/custom');
  });

  it('fetchBlob resolves relative URLs against API base and rejects HTML SPA fallback responses', async () => {
    const fetchMock = vi.fn(async () => new Response('<html><body>SPA</body></html>', {
      status: 200,
      headers: { 'content-type': 'text/html' },
    }));
    vi.stubGlobal('fetch', fetchMock);
    await expect(fetchBlob('/api/v1/document-prep/sessions/s1/pdf')).rejects.toThrow(/HTML/);
    const [calledUrl] = fetchMock.mock.calls[0] as unknown as [string];
    expect(calledUrl).toBe(resolveApiUrl('/api/v1/document-prep/sessions/s1/pdf'));
  });

  it('uploadWithProgress sets default timeout, finishes loading indicator, and rejects with TIMEOUT on hang', async () => {
    let completed = false;
    let recordedTimeout = -1;
    class HangingXHR {
      upload: Record<string, unknown> = {};
      status = 0;
      statusText = '';
      responseText = '';
      timeout = 0;
      ontimeout: (() => void) | null = null;
      onerror: (() => void) | null = null;
      open() {}
      setRequestHeader() {}
      getResponseHeader() { return ''; }
      send() {
        recordedTimeout = this.timeout;
        this.ontimeout?.();
      }
    }
    vi.stubGlobal('XMLHttpRequest', HangingXHR as any);
    await expect(
      uploadWithProgress('/api/v1/document-prep/sessions/s1/pages', new FormData(), {
        onUploadComplete: () => { completed = true; },
      }),
    ).rejects.toMatchObject({ status: 408, category: 'TIMEOUT' });
    expect(recordedTimeout).toBe(DEFAULT_UPLOAD_TIMEOUT_MS);
    expect(completed).toBe(true);
  });
});
