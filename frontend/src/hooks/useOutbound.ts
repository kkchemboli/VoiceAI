import { useState, useEffect, useCallback } from 'react';
import { outboundService, QueueItem } from '../services/outboundService';

export type OutboundTab = 'smart' | 'queue';

export const useOutbound = () => {
  const [activeTab, setActiveTab] = useState<OutboundTab>('smart');
  
  // Smart Dialer State
  const [sheetUrl, setSheetUrl] = useState('');
  const [isSavingUrl, setIsSavingUrl] = useState(false);
  const [isDialing, setIsDialing] = useState(false);
  
  // Queue State
  const [queue, setQueue] = useState<QueueItem[]>([]);
  const [isLoadingQueue, setIsLoadingQueue] = useState(false);
  const [queueError, setQueueError] = useState(false);

  // Initialize
  useEffect(() => {
    const init = async () => {
      const url = await outboundService.getSheetUrl();
      setSheetUrl(url);
    };
    init();
  }, []);

  // Refresh Queue
  const refreshQueue = useCallback(async () => {
    setIsLoadingQueue(true);
    try {
      const data = await outboundService.getQueueStatus();
      setQueue(data);
      setQueueError(false);
    } catch (error) {
      // Keep the last-known queue on screen and flag the failure instead of
      // wiping real rows to the empty state.
      console.error('Failed to fetch queue:', error);
      setQueueError(true);
    } finally {
      setIsLoadingQueue(false);
    }
  }, []);

  // Poll queue
  useEffect(() => {
    refreshQueue();
    const interval = setInterval(refreshQueue, 10000);
    return () => clearInterval(interval);
  }, [refreshQueue]);

  // Handle Save Sheet URL
  const handleSaveSheetUrl = async () => {
    setIsSavingUrl(true);
    try {
      const success = await outboundService.saveSheetUrl(sheetUrl);
      if (success) {
        alert('Google Sheet URL saved successfully!');
      } else {
        alert('Failed to save URL.');
      }
    } catch (error: any) {
      alert(`Error: ${error.message}`);
    } finally {
      setIsSavingUrl(false);
    }
  };

  // Clear the runtime-saved sheet URL (deployment env value, if any, applies again)
  const handleClearSheetUrl = async () => {
    const success = await outboundService.clearSheetUrl();
    if (success) {
      setSheetUrl('');
      alert('Saved Google Sheet URL cleared. The deployment environment value (if any) now applies.');
    } else {
      alert('Failed to clear saved URL.');
    }
  };

  // Handle Start Campaign
  const handleStartBulkCampaign = async () => {
    if (!sheetUrl) {
      alert('Please enter a Google Sheet URL first.');
      return;
    }
    
    setIsDialing(true);
    try {
      await outboundService.triggerBulkCampaign();
      alert('Outbound campaign started! The agent will now call everyone row-by-row.');
      setActiveTab('queue');
      refreshQueue();
    } catch (error: any) {
      alert(`Error starting campaign: ${error.message}`);
    } finally {
      setIsDialing(false);
    }
  };

  return {
    activeTab,
    setActiveTab,
    sheetUrl,
    setSheetUrl,
    isSavingUrl,
    handleSaveSheetUrl,
    isDialing,
    handleStartBulkCampaign,
    queue,
    isLoadingQueue,
    queueError,
    refreshQueue,
    handleClearSheetUrl
  };
};
