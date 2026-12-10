import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { api } from './api';

describe('api service', () => {
  const originalFetch = global.fetch;

  beforeEach(() => {
    vi.restoreAllMocks();
  });

  afterEach(() => {
    global.fetch = originalFetch;
  });

  it('calls POST /api/v1/documents with FormData on uploadDocument', async () => {
    const mockResponse = { document_id: 'doc_123', status: 'SUCCESS', message: 'Document uploaded' };
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => mockResponse
    });
    global.fetch = fetchMock;

    const file = new File(['content'], 'sample.pdf', { type: 'application/pdf' });
    const res = await api.uploadDocument(file, 'Test Doc');

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain('/api/v1/documents');
    expect(init.method).toBe('POST');
    expect(init.body instanceof FormData).toBe(true);
    expect(res).toEqual(mockResponse);
  });

  it('throws readable error joining msg items when detail is an array (FastAPI 422)', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false,
      status: 422,
      statusText: 'Unprocessable Entity',
      json: async () => ({
        detail: [
          { loc: ['body', 'title'], msg: 'Field required', type: 'value_error.missing' },
          { loc: ['body', 'doc_type'], msg: 'Invalid doc_type', type: 'value_error' }
        ]
      })
    });
    global.fetch = fetchMock;

    await expect(api.analyzeDocument('doc_bad')).rejects.toThrow('HTTP 422: Field required; Invalid doc_type');
  });

  it('throws readable error with HTTP status and detail on general failure', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false,
      status: 400,
      statusText: 'Bad Request',
      json: async () => ({ detail: 'Invalid document structure' })
    });
    global.fetch = fetchMock;

    await expect(api.analyzeDocument('doc_bad')).rejects.toThrow('HTTP 400: Invalid document structure');
  });

  it('calls POST /api/v1/exams/generate with source_blueprint_id', async () => {
    const mockResponse = { job_id: 'job_1' };
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => mockResponse
    });
    global.fetch = fetchMock;

    const res = await api.generateExam('bp_123');
    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/exams/generate'),
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({ source_blueprint_id: 'bp_123' })
      })
    );
    expect(res).toEqual(mockResponse);
  });

  it('calls GET /api/v1/exams/{id}/status and GET /api/v1/exams/{id}', async () => {
    const statusResp = { status: 'READY', message: 'Exam ready' };
    const examResp = { exam_id: 'job_1', title: 'Sample', total_questions: 0, questions: [] };

    const fetchMock = vi.fn()
      .mockResolvedValueOnce({ ok: true, json: async () => statusResp })
      .mockResolvedValueOnce({ ok: true, json: async () => examResp });
    global.fetch = fetchMock;

    const statusResult = await api.getExamStatus('job_1');
    expect(statusResult).toEqual(statusResp);
    expect(fetchMock.mock.calls[0][0]).toContain('/api/v1/exams/job_1/status');

    const examResult = await api.getExam('job_1');
    expect(examResult).toEqual(examResp);
    expect(fetchMock.mock.calls[1][0]).toContain('/api/v1/exams/job_1');
  });
});
