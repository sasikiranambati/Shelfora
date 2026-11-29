/**
 * Phase 19: Comprehensive Regression, Edge-Case, Localization, Security & Offline Safety Audit Tests
 */
import React from 'react';
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

import { detectDefaultBasisUnit, detectIsLooseProduct } from '../utils/looseProductPricing';
import { parseMultilingualVoiceBill } from '../utils/multilingualVoiceParser';
import { createSale as recordSale } from '../services/salesService';
import { salesApi } from '../api/sales';
import { notificationsApi } from '../api/notifications';
import { authApi } from '../api/auth';
import { getAlerts, subscribeToAlerts } from '../services/alertService';
import { getQueuedSales, getQueuedInventory, clearAllQueues } from '../services/offlineQueue';
import { AuthContext } from '../context/authContextDef';
import { LanguageProvider } from '../i18n/LanguageContext';
import { LANGUAGES } from '../i18n/languages';
import { translationsMap } from '../i18n/locales';
import { Settings } from '../pages/Settings';
import { Login } from '../pages/Login';
import { Navbar } from '../components/Navbar';
import { NotificationsPanel } from '../components/NotificationsPanel';
import { isDemoLoginEnabled, loginAsDemo } from '../services/authService';
import type { Product } from '../types/product';

class MemoryStorage implements Storage {
  private map = new Map<string, string>();
  get length() {
    return this.map.size;
  }
  clear() {
    this.map.clear();
  }
  getItem(k: string) {
    return this.map.has(k) ? this.map.get(k)! : null;
  }
  key(i: number) {
    return Array.from(this.map.keys())[i] ?? null;
  }
  removeItem(k: string) {
    this.map.delete(k);
  }
  setItem(k: string, v: string) {
    this.map.set(k, String(v));
  }
}

beforeEach(() => {
  vi.restoreAllMocks();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('Phase 19 — Unit Conversion & Basis Detection Safeguards', () => {
  it('never misclassifies bottle/roll/kilogram via substring bugs', () => {
    expect(detectDefaultBasisUnit('bottle', false)).toBe('bottle');
    expect(detectDefaultBasisUnit('roll', false)).toBe('roll');
    expect(detectDefaultBasisUnit('kilogram', true)).toBe('kg');
    expect(detectDefaultBasisUnit('litre', true)).toBe('L');
    expect(detectDefaultBasisUnit('ml', true)).toBe('L');
    expect(detectIsLooseProduct('Toor Dal', 'packet')).toBe(true);
    expect(detectIsLooseProduct('Glass Bottle Cleaner', 'bottle')).toBe(false);
  });

  it('forwards selected gram unit to /api/v1/sales instead of dropping unit', async () => {
    const mockSaleResp = {
      id: 'sale-gram-1',
      shop_id: 'shop-1',
      total_amount: 30,
      payment_method: 'cash',
      items: [{ id: 'si-1', sale_id: 'sale-gram-1', product_id: 'dal-1', quantity: 0.5, unit_price: 60 }],
      created_at: new Date().toISOString(),
    };
    const spy = vi.spyOn(salesApi, 'createSale').mockResolvedValue(mockSaleResp);

    await recordSale({
      items: [{ productId: 'dal-1', name: 'Toor Dal', quantity: 500, unit: 'g', price: 60 }],
      paymentMethod: 'Cash',
    });

    expect(spy).toHaveBeenCalledWith({
      items: [{ product_id: 'dal-1', quantity: 500, unit: 'g', unit_price: 60 }],
      payment_method: 'cash',
    });
  });

  it('InvoiceScanner uses authenticated Bearer fetch for Excel export and passes conversion_factor', () => {
    const src = readFileSync(resolve(__dirname, '../pages/InvoiceScanner.tsx'), 'utf8');
    expect(src).not.toMatch(/<a[^>]+href=\{`\/api\/v1\/invoices\/\$\{extractedData\.id\}\/excel`/);
    expect(src).toMatch(/fetch\(resolveApiUrl\(`\/api\/v1\/invoices\/\$\{extractedData\.id\}\/excel`\),\s*\{\s*headers\s*\}\)/);
    expect(src).toMatch(/conversion_factor:\s*Number\(i\.conversion_factor\)/);
    expect(src).toMatch(/inventory_unit:\s*normInvUnit!/);
  });
});

describe('Phase 19 — Voice-to-Bill Edge Cases & Accuracy', () => {
  const catalog: Product[] = [
    {
      id: 'sugar-1',
      name: 'Sugar',
      category: 'Staples',
      stock: 10,
      unit: 'kg',
      price: 50,
      sellingPrice: 50,
      reorderLevel: 2,
      minStock: 2,
      priceBasisQuantity: 1,
      priceBasisUnit: 'kg',
      pricingStatus: 'VERIFIED',
    },
    {
      id: 'salt-1',
      name: 'Tata Salt 1kg',
      category: 'Staples',
      stock: 1,
      unit: 'packet',
      price: 28,
      sellingPrice: 28,
      reorderLevel: 5,
      minStock: 5,
      priceBasisQuantity: 1,
      priceBasisUnit: 'packet',
      pricingStatus: 'VERIFIED',
    },
  ];

  it('defaults quantity to 1 in selling unit when quantity omitted and handles grams + insufficient stock', () => {
    const single = parseMultilingualVoiceBill('sugar', catalog, 'en-IN');
    expect(single.matched_items).toHaveLength(1);
    expect(single.matched_items[0].quantity).toBe(1);
    expect(single.matched_items[0].total_price).toBe(50);

    const grams = parseMultilingualVoiceBill('250 g sugar', catalog, 'en-IN');
    expect(grams.matched_items).toHaveLength(1);
    expect(grams.matched_items[0].quantity).toBe(0.25);
    expect(grams.matched_items[0].total_price).toBe(12.5);

    const insufficient = parseMultilingualVoiceBill('5 tata salt 1kg', catalog, 'en-IN');
    expect(insufficient.matched_items).toHaveLength(1);
    expect(insufficient.matched_items[0].is_insufficient_stock).toBe(true);
    expect(insufficient.matched_items[0].available_stock).toBe(1);
  });
});

describe('Phase 19 — Notification Backend Isolation & Offline Queue Node Safety', () => {
  it('getAlerts returns empty array when authenticated backend returns empty list (no stale local leak)', async () => {
    const storage = new MemoryStorage();
    storage.setItem(
      'shoppulse_alerts_local_u1',
      JSON.stringify([{ id: 'stale-1', title: 'Stale Demo Alert', message: 'Should not leak', isRead: false }]),
    );
    vi.stubGlobal('localStorage', storage);
    vi.stubGlobal('sessionStorage', new MemoryStorage());
    vi.spyOn(authApi, 'isAuthenticated').mockReturnValue(true);
    vi.spyOn(notificationsApi, 'getNotifications').mockResolvedValue({
      items: [],
      total: 0,
      unread_count: 0,
      skip: 0,
      limit: 50,
    });

    const alerts = await getAlerts();
    expect(alerts).toEqual([]);
  });

  it('subscribeToAlerts polls backend notifications and unsubscribes cleanly when authenticated', async () => {
    const session = new MemoryStorage();
    session.setItem('shoppulse_local_session', JSON.stringify({ uid: 'u-auth-1', role: 'owner', shopName: 'S1' }));
    vi.stubGlobal('localStorage', new MemoryStorage());
    vi.stubGlobal('sessionStorage', session);
    const clearSpy = vi.fn();
    vi.stubGlobal('window', {
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      setInterval: vi.fn(() => 42),
      clearInterval: clearSpy,
      dispatchEvent: vi.fn(),
    });
    vi.spyOn(authApi, 'isAuthenticated').mockReturnValue(true);
    const notifSpy = vi.spyOn(notificationsApi, 'getNotifications').mockResolvedValue({
      items: [
        {
          id: 'n-1',
          user_id: 'u-auth-1',
          shop_id: 'shop-1',
          title: 'Low Stock Alert',
          message: 'Sugar below threshold',
          category: 'inventory',
          priority: 'high',
          is_read: false,
          created_at: new Date().toISOString(),
        },
      ],
      total: 1,
      unread_count: 1,
      skip: 0,
      limit: 50,
    });

    const received = await new Promise<any[]>((resolvePromise) => {
      const unsub = subscribeToAlerts((items) => {
        if (items.length > 0) {
          unsub();
          resolvePromise(items);
        }
      });
    });

    expect(notifSpy).toHaveBeenCalled();
    expect(received[0].title).toBe('Low Stock Alert');
    expect(clearSpy).toHaveBeenCalledWith(42);
  });

  it('offlineQueue handles missing localStorage gracefully without throwing ReferenceError', () => {
    expect(() => getQueuedSales('u-node')).not.toThrow();
    expect(() => getQueuedInventory('u-node')).not.toThrow();
    expect(() => clearAllQueues('u-node')).not.toThrow();
    expect(getQueuedSales('u-node')).toEqual([]);
    expect(getQueuedInventory('u-node')).toEqual([]);
  });
});

describe('Phase 19 — Full Shell, Settings & Notifications Localization Across All 13 Languages', () => {
  it('renders localized Settings, Navbar, and NotificationsPanel in every supported language without English leakage', () => {
    const mem = new MemoryStorage();
    const docStub = { documentElement: { dir: 'ltr', lang: 'en' } };
    vi.stubGlobal('localStorage', mem);
    vi.stubGlobal('sessionStorage', new MemoryStorage());
    vi.stubGlobal('document', docStub);
    vi.stubGlobal('window', {
      localStorage: mem,
      sessionStorage: new MemoryStorage(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    });

    const mockAuth: any = {
      firebaseUser: { uid: 'u-lang-1', email: 'owner@test.com' },
      userProfile: {
        uid: 'u-lang-1',
        email: 'owner@test.com',
        displayName: 'Test Owner',
        shopName: 'Test Kirana',
        role: 'owner',
        theme: 'light',
        language: 'en',
        createdAt: new Date().toISOString(),
        lastLogin: new Date().toISOString(),
      },
      user: { uid: 'u-lang-1', email: 'owner@test.com', displayName: 'Test Owner', shopName: 'Test Kirana', role: 'owner' },
      loading: false,
      error: null,
      login: vi.fn(),
      loginDemo: vi.fn(),
      loginWithGoogle: vi.fn(),
      register: vi.fn(),
      logout: vi.fn(),
      resetPassword: vi.fn(),
      refreshProfile: vi.fn(),
      updateProfile: vi.fn(),
      setLanguage: vi.fn(),
      setTheme: vi.fn(),
    };

    for (const lang of LANGUAGES) {
      mem.setItem('shelfora_language', lang.code);
      const dict = translationsMap[lang.code];
      const settingsHtml = renderToStaticMarkup(
        <AuthContext.Provider value={mockAuth}>
          <LanguageProvider>
            <Settings shopName="Test Kirana" setActivePage={vi.fn()} onLogout={vi.fn()} />
          </LanguageProvider>
        </AuthContext.Provider>,
      );
      expect(settingsHtml).toContain(dict.settings.smartNotifTitle);
      expect(settingsHtml).toContain(dict.settings.invAlertsTitle);
      expect(settingsHtml).toContain(dict.settings.pushAlertsDesc);
      expect(settingsHtml).toContain(dict.settings.logOut);

      const navbarHtml = renderToStaticMarkup(
        <AuthContext.Provider value={mockAuth}>
          <LanguageProvider>
            <Navbar
              activePage="dashboard"
              setActivePage={vi.fn()}
              shopName="Test Kirana"
              isLoggedIn={true}
              onOpenSearch={vi.fn()}
              onOpenMobileMenu={vi.fn()}
            />
          </LanguageProvider>
        </AuthContext.Provider>,
      );
      expect(navbarHtml).toContain(dict.nav.searchPlaceholder);
      expect(navbarHtml).toContain(dict.nav.currentSection);

      const notifHtml = renderToStaticMarkup(
        <AuthContext.Provider value={mockAuth}>
          <LanguageProvider>
            <NotificationsPanel isOpen={true} onClose={vi.fn()} setActivePage={vi.fn()} />
          </LanguageProvider>
        </AuthContext.Provider>,
      );
      expect(notifHtml).toContain(dict.notifications.title);
      expect(notifHtml).toContain(dict.notifications.allCaughtUpExclaim);
    }
  });
});

describe('Production Hardening — Demo Login Disabled Outside Development', () => {
  it('allows demo login in development/test and blocks + hides it in production', async () => {
    const mem = new MemoryStorage();
    vi.stubGlobal('localStorage', mem);
    vi.stubGlobal('sessionStorage', new MemoryStorage());
    vi.stubGlobal('window', {
      localStorage: mem,
      sessionStorage: new MemoryStorage(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    });

    const mockAuth: any = {
      firebaseUser: null,
      userProfile: null,
      user: null,
      loading: false,
      error: null,
      login: vi.fn(),
      loginDemo: vi.fn(),
      loginWithGoogle: vi.fn(),
      register: vi.fn(),
      logout: vi.fn(),
      resetPassword: vi.fn(),
      refreshProfile: vi.fn(),
      updateProfile: vi.fn(),
      setLanguage: vi.fn(),
      setTheme: vi.fn(),
    };

    expect(isDemoLoginEnabled()).toBe(true);
    const devHtml = renderToStaticMarkup(
      <AuthContext.Provider value={mockAuth}>
        <LanguageProvider>
          <Login setActivePage={vi.fn()} onLoginSuccess={vi.fn()} />
        </LanguageProvider>
      </AuthContext.Provider>,
    );
    expect(devHtml).toContain('Try 1-Click Demo');

    const origDev = import.meta.env.DEV;
    const origProd = import.meta.env.PROD;
    const loginSpy = vi.spyOn(authApi, 'login');
    try {
      (import.meta.env as any).DEV = false;
      (import.meta.env as any).PROD = true;

      expect(isDemoLoginEnabled()).toBe(false);
      await expect(loginAsDemo()).rejects.toThrow(/disabled in production/i);
      expect(loginSpy).not.toHaveBeenCalled();

      const prodHtml = renderToStaticMarkup(
        <AuthContext.Provider value={mockAuth}>
          <LanguageProvider>
            <Login setActivePage={vi.fn()} onLoginSuccess={vi.fn()} />
          </LanguageProvider>
        </AuthContext.Provider>,
      );
      expect(prodHtml).not.toContain('Try 1-Click Demo');
      expect(prodHtml).not.toContain('Enter Demo Store');
    } finally {
      (import.meta.env as any).DEV = origDev;
      (import.meta.env as any).PROD = origProd;
      loginSpy.mockRestore();
    }
  });
});
