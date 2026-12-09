import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import React from 'react';
import { GenerateExamFlow } from './GenerateExamFlow';
import { api } from '../services/api';

describe('GenerateExamFlow', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it('executes upload -> analysis -> generate (with source_blueprint_id) -> polling (with job_id) and displays questions when READY', async () => {
    vi.spyOn(api, 'uploadDocument').mockResolvedValue({ document_id: 'doc_1', status: 'SUCCESS', message: 'Uploaded' });
    vi.spyOn(api, 'analyzeDocument').mockResolvedValue({ blueprint_id: 'bp_1' });
    vi.spyOn(api, 'generateExam').mockResolvedValue({ job_id: 'job_123' });
    vi.spyOn(api, 'getExamStatus').mockResolvedValue({ status: 'READY', message: 'Exam is ready' });
    vi.spyOn(api, 'getExam').mockResolvedValue({
      exam_id: 'job_123',
      title: 'Generated Systems Exam',
      total_questions: 1,
      questions: [{
        question_id: 'q_1',
        sequence_order: 1,
        question_type: 'MULTIPLE_CHOICE',
        prompt: 'What does CPU stand for?',
        options: ['Central Processing Unit', 'Computer Power Unit'],
        points: 5
      }]
    });

    render(<GenerateExamFlow />);

    const titleInput = screen.getByLabelText(/Exam Title/i);
    const fileInput = screen.getByLabelText(/Exam Sample File/i);
    const submitButton = screen.getByRole('button', { name: /Generate Practice Exam/i });

    fireEvent.change(titleInput, { target: { value: 'Generated Systems Exam' } });
    const sampleFile = new File(['mock content'], 'exam.pdf', { type: 'application/pdf' });
    fireEvent.change(fileInput, { target: { files: [sampleFile] } });
    fireEvent.click(submitButton);

    await waitFor(() => {
      expect(api.uploadDocument).toHaveBeenCalledWith(sampleFile, 'Generated Systems Exam');
      expect(api.analyzeDocument).toHaveBeenCalledWith('doc_1');
      expect(api.generateExam).toHaveBeenCalledWith('bp_1');
      expect(api.getExamStatus).toHaveBeenCalledWith('job_123');
      expect(screen.getByText('Generated Systems Exam')).toBeInTheDocument();
      expect(screen.getByText(/What does CPU stand for\?/i)).toBeInTheDocument();
    });
  });

  it('displays error message when status returns FAILED', async () => {
    vi.spyOn(api, 'uploadDocument').mockResolvedValue({ document_id: 'doc_1', status: 'SUCCESS', message: 'Uploaded' });
    vi.spyOn(api, 'analyzeDocument').mockResolvedValue({ blueprint_id: 'bp_1' });
    vi.spyOn(api, 'generateExam').mockResolvedValue({ job_id: 'job_fail' });
    vi.spyOn(api, 'getExamStatus').mockResolvedValue({
      status: 'FAILED',
      message: 'Failed to extract questions from input syllabus.'
    });

    render(<GenerateExamFlow />);

    const titleInput = screen.getByLabelText(/Exam Title/i);
    const fileInput = screen.getByLabelText(/Exam Sample File/i);
    const submitButton = screen.getByRole('button', { name: /Generate Practice Exam/i });

    fireEvent.change(titleInput, { target: { value: 'Fail Exam' } });
    const sampleFile = new File(['mock content'], 'exam.pdf', { type: 'application/pdf' });
    fireEvent.change(fileInput, { target: { files: [sampleFile] } });
    fireEvent.click(submitButton);

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent('Failed to extract questions from input syllabus.');
    });
  });
});
