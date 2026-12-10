import { Navigate, Route, Routes } from "react-router-dom";

import { AppShell } from "./components/AppShell";
import { RequireAdmin, RequireAuth, RequireReader } from "./components/guards";
import { ApplicationDetail } from "./pages/ApplicationDetail";
import { Applications } from "./pages/Applications";
import { Dashboard } from "./pages/Dashboard";
import { DemoEntry } from "./pages/DemoEntry";
import { Emails } from "./pages/Emails";
import { Review } from "./pages/Review";
import { Forbidden } from "./pages/Forbidden";
import { JobFinder } from "./pages/JobFinder";
import { JobsAdmin } from "./pages/JobsAdmin";
import { Login } from "./pages/Login";
import { Schedule } from "./pages/Schedule";

export default function App() {
  return (
    <Routes>
      <Route path="/login" element={<Login />} />
      <Route path="/demo" element={<DemoEntry />} />

      <Route
        element={
          <RequireAuth>
            <AppShell />
          </RequireAuth>
        }
      >
        <Route
          index
          element={
            <RequireReader>
              <Dashboard />
            </RequireReader>
          }
        />
        <Route
          path="schedule"
          element={
            <RequireReader>
              <Schedule />
            </RequireReader>
          }
        />
        <Route
          path="applications"
          element={
            <RequireReader>
              <Applications />
            </RequireReader>
          }
        />
        <Route
          path="applications/:id"
          element={
            <RequireReader>
              <ApplicationDetail />
            </RequireReader>
          }
        />
        <Route
          path="emails"
          element={
            <RequireReader>
              <Emails />
            </RequireReader>
          }
        />
        <Route
          path="review"
          element={
            <RequireReader>
              <Review />
            </RequireReader>
          }
        />
        <Route
          path="finder"
          element={
            <RequireReader>
              <JobFinder />
            </RequireReader>
          }
        />
        <Route
        path="jobs"
        element={
          <RequireAdmin>
            <JobsAdmin />
          </RequireAdmin>
        }
        />
        <Route path="forbidden" element={<Forbidden />} />
      </Route>

      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  );
}
