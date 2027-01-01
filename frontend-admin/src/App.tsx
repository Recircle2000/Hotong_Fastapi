import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";

import { AdminLayout } from "./components/AdminLayout";
import { ProtectedRoute } from "./components/ProtectedRoute";
import { EmergencyNoticePage } from "./pages/EmergencyNoticePage";
import { LoginPage } from "./pages/LoginPage";
import { NoticesPage } from "./pages/NoticesPage";
import { ShuttleScheduleTypesPage } from "./pages/ShuttleScheduleTypesPage";
import { ShuttleStationsPage } from "./pages/ShuttleStationsPage";
import { TaxiLocationsPage } from "./pages/TaxiLocationsPage";
import { TaxiPartiesPage } from "./pages/TaxiPartiesPage";
import { TaxiReportsPage } from "./pages/TaxiReportsPage";
import { TaxiSanctionsPage } from "./pages/TaxiSanctionsPage";
import { ShuttleTimetablePage } from "./pages/ShuttleTimetablePage";
import { CityBusMapPage } from "./pages/CityBusMapPage";
import { CityBusReleasesPage } from "./pages/CityBusReleasesPage";
import { CityBusTimetablePage } from "./pages/CityBusTimetablePage";
import { ShuttleDelayReportsPage } from "./pages/ShuttleDelayReportsPage";
import { WeatherSettingsPage } from "./pages/WeatherSettingsPage";
import { AiSettingsPage } from "./pages/AiSettingsPage";
import { AiGuidesPage } from "./pages/AiGuidesPage";
import { AiErrorReportsPage } from "./pages/AiErrorReportsPage";

export function App() {
  return (
    <BrowserRouter basename="/admin-v2">
      <Routes>
        <Route path="/login" element={<LoginPage />} />
        <Route element={<ProtectedRoute />}>
          <Route element={<AdminLayout />}>
            <Route index element={<Navigate to="/notices" replace />} />
            <Route path="/emergency-notices" element={<EmergencyNoticePage />} />
            <Route path="/notices" element={<NoticesPage />} />
            <Route path="/shuttle" element={<ShuttleTimetablePage />} />
            <Route path="/shuttle/schedule-types" element={<ShuttleScheduleTypesPage />} />
            {/* 예전 전체 시간표 주소. 즐겨찾기를 위해 남겨 둔다. */}
            <Route path="/shuttle/timetable" element={<Navigate to="/shuttle" replace />} />
            <Route path="/shuttle-stations" element={<ShuttleStationsPage />} />
            <Route path="/shuttle-delays" element={<ShuttleDelayReportsPage />} />
            <Route path="/city-bus" element={<CityBusTimetablePage />} />
            <Route path="/city-bus/map" element={<CityBusMapPage />} />
            <Route path="/city-bus/releases" element={<CityBusReleasesPage />} />
            <Route path="/taxi-locations" element={<TaxiLocationsPage />} />
            <Route path="/taxi-parties" element={<TaxiPartiesPage />} />
            <Route path="/taxi-reports" element={<TaxiReportsPage />} />
            <Route path="/taxi-sanctions" element={<TaxiSanctionsPage />} />
            <Route path="/weather" element={<WeatherSettingsPage />} />
            <Route path="/ai" element={<AiSettingsPage />} />
            <Route path="/ai/guides" element={<AiGuidesPage />} />
            <Route path="/ai/reports" element={<AiErrorReportsPage />} />
          </Route>
        </Route>
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
    </BrowserRouter>
  );
}
