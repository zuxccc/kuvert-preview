import {initializeAppearance} from './appearance';
import React from 'react';
import ReactDOM from 'react-dom/client';
import WebProfile from './WebProfile';
import './style.css';
import './web-profile.css';
import './kuvert.css';
initializeAppearance();
ReactDOM.createRoot(document.getElementById('root')!).render(<React.StrictMode><WebProfile /></React.StrictMode>);
