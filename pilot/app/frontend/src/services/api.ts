import { ExamDetails } from '../types/exam';

const BASE_URL = import.meta.env?.VITE_API_BASE_URL || 'http://localhost:8000';

export interface UploadDocumentResponse {
  document_id: string;
  status: string;
  message: string;
}

export interface AnalyzeDocumentResponse {
  blueprint_id: string;
}

export interface GenerateExamResponse {
  job_id: string;
}

export interface ExamStatusResponse {
  status: 'PENDING' | 'GENERATING' | 'READY' | 'FAILED';
  message?: string;
}

async function handleResponse<T>(res: Response): Promise<T> {
  if (!res.ok) {
    let detail = '';
    try {
      const errorData = await res.json();
      if (Array.isArray(errorData?.detail)) {
        detail = errorData.detail
          .map((item: any) => (typeof item === 'object' && item?.msg ? item.msg : String(item)))
          .join('; ');
      } else if (typeof errorData?.detail === 'string') {
        detail = errorData.detail;
      } else if (errorData?.detail) {
        detail = JSON.stringify(errorData.detail);
      } else {
        detail = JSON.stringify(errorData);
      }
    } catch {
      detail = await res.text().catch(() => '');
    }
    throw new Error(`HTTP ${res.status}: ${detail || res.statusText}`);
  }
  return res.json() as Promise<T>;
}

export const api = {
  async uploadDocument(file: File, title: string): Promise<UploadDocumentResponse> {
    const formData = new FormData();
    formData.append('file', file);
    formData.append('title', title);
    formData.append('doc_type', 'EXAM_SAMPLE');

    const res = await fetch(`${BASE_URL}/api/v1/documents`, {
      method: 'POST',
      body: formData
    });
    return handleResponse<UploadDocumentResponse>(res);
  },

  async analyzeDocument(documentId: string): Promise<AnalyzeDocumentResponse> {
    const res = await fetch(`${BASE_URL}/api/v1/documents/${documentId}/analysis`, {
      method: 'POST'
    });
    return handleResponse<AnalyzeDocumentResponse>(res);
  },

  async generateExam(blueprintId: string): Promise<GenerateExamResponse> {
    const res = await fetch(`${BASE_URL}/api/v1/exams/generate`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json'
      },
      body: JSON.stringify({ source_blueprint_id: blueprintId })
    });
    return handleResponse<GenerateExamResponse>(res);
  },

  async getExamStatus(examId: string): Promise<ExamStatusResponse> {
    const res = await fetch(`${BASE_URL}/api/v1/exams/${examId}/status`, {
      method: 'GET'
    });
    return handleResponse<ExamStatusResponse>(res);
  },

  async getExam(examId: string): Promise<ExamDetails> {
    const res = await fetch(`${BASE_URL}/api/v1/exams/${examId}`, {
      method: 'GET'
    });
    return handleResponse<ExamDetails>(res);
  }
};
