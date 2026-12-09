import React, { useState, useEffect, useRef } from 'react';
import { api } from '../services/api';
import { PracticeExamView } from './PracticeExamView';

type Step = 'IDLE' | 'UPLOADING' | 'ANALYZING' | 'GENERATING' | 'POLLING' | 'READY' | 'FAILED' | 'TIMED_OUT';

export const GenerateExamFlow: React.FC = () => {
  const [title, setTitle] = useState<string>('');
  const [file, setFile] = useState<File | null>(null);
  const [step, setStep] = useState<Step>('IDLE');
  const [statusMessage, setStatusMessage] = useState<string>('');
  const [examId, setExamId] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const pollTimeoutRef = useRef<number | null>(null);
  const isMountedRef = useRef<boolean>(true);
  const startTimeRef = useRef<number>(0);

  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
      if (pollTimeoutRef.current) {
        window.clearTimeout(pollTimeoutRef.current);
      }
    };
  }, []);

  const startPolling = (targetExamId: string) => {
    startTimeRef.current = Date.now();
    const MAX_DURATION_MS = 5 * 60 * 1000;

    const poll = async () => {
      if (!isMountedRef.current) {
        return;
      }

      if (Date.now() - startTimeRef.current > MAX_DURATION_MS) {
        if (isMountedRef.current) {
          setStep('TIMED_OUT');
          setErrorMessage('Exam generation timed out after 5 minutes.');
        }
        return;
      }

      try {
        const res = await api.getExamStatus(targetExamId);
        if (!isMountedRef.current) return;

        setStatusMessage(res.message || `Status: ${res.status}`);

        if (res.status === 'READY') {
          setStep('READY');
          return;
        }

        if (res.status === 'FAILED') {
          setStep('FAILED');
          setErrorMessage(res.message || 'Exam generation failed on the server.');
          return;
        }

        pollTimeoutRef.current = window.setTimeout(poll, 2000);
      } catch (err: unknown) {
        if (!isMountedRef.current) return;
        setStep('FAILED');
        setErrorMessage(err instanceof Error ? err.message : 'Error polling exam status');
      }
    };

    poll();
  };

  const handleStartFlow = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!file || !title.trim()) {
      setErrorMessage('Please provide both an exam document and a title.');
      return;
    }

    setErrorMessage(null);
    try {
      setStep('UPLOADING');
      setStatusMessage('Uploading document...');
      const docRes = await api.uploadDocument(file, title.trim());

      setStep('ANALYZING');
      setStatusMessage('Analyzing syllabus and content...');
      const blueprintRes = await api.analyzeDocument(docRes.document_id);

      setStep('GENERATING');
      setStatusMessage('Requesting exam generation...');
      const examRes = await api.generateExam(blueprintRes.blueprint_id);
      const generatedJobId = examRes.job_id;
      setExamId(generatedJobId);

      setStep('POLLING');
      setStatusMessage('Generating exam questions...');
      startPolling(generatedJobId);
    } catch (err: unknown) {
      if (!isMountedRef.current) return;
      setStep('FAILED');
      setErrorMessage(err instanceof Error ? err.message : 'Operation failed');
    }
  };

  if (step === 'READY' && examId) {
    return <PracticeExamView examId={examId} />;
  }

  return (
    <div style={{ maxWidth: '600px', margin: '2rem auto', padding: '1.5rem', border: '1px solid #ddd', borderRadius: '8px' }}>
      <h2>Generate Practice Exam</h2>
      <form onSubmit={handleStartFlow}>
        <div style={{ marginBottom: '1rem' }}>
          <label htmlFor="exam-title" style={{ display: 'block', fontWeight: 'bold', marginBottom: '0.5rem' }}>
            Exam Title
          </label>
          <input
            id="exam-title"
            type="text"
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            placeholder="e.g. Midterm 1: Computer Systems"
            style={{ width: '100%', padding: '0.5rem' }}
            disabled={step !== 'IDLE' && step !== 'FAILED' && step !== 'TIMED_OUT'}
          />
        </div>

        <div style={{ marginBottom: '1rem' }}>
          <label htmlFor="doc-file" style={{ display: 'block', fontWeight: 'bold', marginBottom: '0.5rem' }}>
            Exam Sample File
          </label>
          <input
            id="doc-file"
            type="file"
            onChange={(e) => setFile(e.target.files?.[0] || null)}
            style={{ width: '100%' }}
            disabled={step !== 'IDLE' && step !== 'FAILED' && step !== 'TIMED_OUT'}
          />
        </div>

        <button
          type="submit"
          disabled={step !== 'IDLE' && step !== 'FAILED' && step !== 'TIMED_OUT'}
          style={{ padding: '0.6rem 1.2rem', backgroundColor: '#0066cc', color: '#fff', border: 'none', borderRadius: '4px', cursor: 'pointer' }}
        >
          Generate Practice Exam
        </button>
      </form>

      {step !== 'IDLE' && (
        <div style={{ marginTop: '1.5rem', padding: '1rem', background: '#f8f9fa', borderRadius: '4px' }}>
          <p><strong>Step:</strong> {step}</p>
          <p><strong>Status:</strong> {statusMessage}</p>
        </div>
      )}

      {errorMessage && (
        <div role="alert" style={{ marginTop: '1rem', color: '#c00' }}>
          {errorMessage}
        </div>
      )}
    </div>
  );
};
