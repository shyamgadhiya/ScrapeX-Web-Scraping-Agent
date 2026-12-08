'use client';

import React from 'react';
import { ArrowUp, Square, SlidersHorizontal } from 'lucide-react';
import { YouTubeIcon } from '@/components/SourceIcons';
import { ScrapeSettings, ScrapeSource } from '@/types';

interface ChatInputProps {
  input: string;
  setInput: (value: string) => void;
  onSubmit: (e: React.FormEvent) => void;
  onStop: () => void;
  isStreaming: boolean;
  settings: ScrapeSettings;
  selectedSources: ScrapeSource[];
  onToggleSource: (source: ScrapeSource) => void;
  onOpenSettings: () => void;
  disabled?: boolean;
}

export default function ChatInput({
  input,
  setInput,
  onSubmit,
  onStop,
  isStreaming,
  settings,
  selectedSources,
  onToggleSource,
  onOpenSettings,
  disabled = false,
}: ChatInputProps) {
  const textareaRef = React.useRef<HTMLTextAreaElement>(null);

  React.useEffect(() => {
    if (textareaRef.current) {
      textareaRef.current.style.height = 'auto';
      textareaRef.current.style.height = `${Math.min(textareaRef.current.scrollHeight, 200)}px`;
    }
  }, [input]);

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      if (!isStreaming && input.trim() && !disabled) {
        onSubmit(e);
      }
    }
  };

  const ytActive = selectedSources.includes('youtube');

  const getPlaceholder = () => {
    if (isStreaming) return 'ScrapeX is searching and streaming... (Click stop to cancel)';
    if (ytActive) return 'Paste a YouTube link or search YouTube videos & transcripts...';
    return 'Search, scrape, extract, or compare any web data...';
  };

  return (
    /* 3/4 of screen container matching user request */
    <div className="w-full max-w-[90%] md:max-w-[75%] mx-auto px-2 pb-6">
      <div className="rounded-3xl border border-zinc-300 bg-white shadow-lg focus-within:border-zinc-950 focus-within:ring-2 focus-within:ring-zinc-950/10 focus-within:shadow-xl transition-all p-3">
        <form onSubmit={onSubmit} className="flex flex-col">
          {/* Main Input Textarea */}
          <textarea
            ref={textareaRef}
            rows={1}
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={handleKeyDown}
            placeholder={getPlaceholder()}
            disabled={disabled}
            className="w-full resize-none bg-transparent px-3 py-2.5 text-sm sm:text-base text-zinc-950 placeholder-zinc-400 focus:outline-none max-h-48 min-h-[52px] leading-relaxed"
          />

          {/* Bottom Bar inside Input Box */}
          <div className="flex flex-wrap items-center justify-between gap-2 px-2 pt-2 border-t border-zinc-100">
            {/* Tuning pills & Priority Source toggles */}
            <div className="flex flex-wrap items-center gap-2">
              <button
                type="button"
                onClick={onOpenSettings}
                className="flex items-center gap-2 px-3 py-1.5 rounded-xl bg-zinc-50 border border-zinc-200 text-xs font-mono text-zinc-700 hover:text-zinc-950 hover:border-zinc-400 transition-colors cursor-pointer"
                title="Configure Agent parameters"
              >
                <SlidersHorizontal className="w-3.5 h-3.5 text-zinc-500" />
                <span>k = {settings.topK}</span>
                <span className="text-zinc-300">|</span>
                <span>temp = {settings.temperature}</span>
              </button>

              {/* Priority Source Toggle (Agent-Reach + Bright Data fallback) */}
              <button
                type="button"
                disabled={isStreaming}
                onClick={() => onToggleSource('youtube')}
                className={`flex items-center gap-1.5 px-3 py-1.5 rounded-xl text-xs font-medium border transition-all cursor-pointer ${
                  ytActive
                    ? 'bg-zinc-950 text-white border-zinc-950 shadow-2xs'
                    : 'bg-zinc-50 text-zinc-700 border-zinc-200 hover:text-zinc-950 hover:border-zinc-400'
                }`}
                title="Prioritize YouTube scraping & transcripts (Agent-Reach + Bright Data fallback)"
              >
                <YouTubeIcon className={`w-3.5 h-3.5 ${ytActive ? 'text-rose-400' : 'text-zinc-500'}`} />
                <span>YouTube</span>
              </button>

              <span className="hidden lg:inline-block text-xs text-zinc-400 ml-1">
                Shift + Enter for new line
              </span>
            </div>

            {/* Submit / Stop Button */}
            <div className="flex items-center gap-2 ml-auto">
              {isStreaming ? (
                <button
                  type="button"
                  onClick={onStop}
                  className="flex items-center gap-2 px-4 py-2 rounded-2xl bg-zinc-950 hover:bg-zinc-800 text-white text-xs sm:text-sm font-semibold shadow-xs transition-all cursor-pointer"
                >
                  <Square className="w-3.5 h-3.5 fill-current" />
                  <span>Stop</span>
                </button>
              ) : (
                <button
                  type="submit"
                  disabled={!input.trim() || disabled}
                  className="flex items-center justify-center w-10 h-10 rounded-2xl bg-zinc-950 hover:bg-zinc-800 disabled:opacity-30 disabled:hover:bg-zinc-950 text-white shadow-xs transition-all cursor-pointer"
                  title="Run Scraping Query"
                >
                  <ArrowUp className="w-5 h-5 stroke-[2.5]" />
                </button>
              )}
            </div>
          </div>
        </form>
      </div>
    </div>
  );
}
