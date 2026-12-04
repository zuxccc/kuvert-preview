import {initializeAppearance} from './appearance';
import React from 'react';
import ReactDOM from 'react-dom/client';
import App from './App';
import './style.css';
import './kuvert.css';
initializeAppearance();
ReactDOM.createRoot(document.getElementById('root')!).render(<React.StrictMode><App /></React.StrictMode>);
