'use strict';

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('maowangDesktop', {
  getState: () => ipcRenderer.invoke('maowang:getState'),
  restartService: (id) => ipcRenderer.invoke('maowang:restartService', id),
  openFolder: (kind) => ipcRenderer.invoke('maowang:openFolder', kind),
  openExternal: (url) => ipcRenderer.invoke('maowang:openExternal', url),
  onState: (cb) => {
    const listener = (_ev, state) => cb(state);
    ipcRenderer.on('backend:state', listener);
    return () => ipcRenderer.removeListener('backend:state', listener);
  },
  onLog: (cb) => {
    const listener = (_ev, payload) => cb(payload);
    ipcRenderer.on('backend:log', listener);
    return () => ipcRenderer.removeListener('backend:log', listener);
  },
});
