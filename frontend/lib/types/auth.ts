export type WorkMode = "field" | "sales" | "both";

// Mirrors backend/app/domain/value_objects/role.py. "hr" is company-wide
// monitoring with no administrative authority: it reads every officer's
// data and can act on none of it (officer_scope.sees_all_officers is true
// for HR, can_supervise_officer is false). Until it was listed here the
// role existed in the API and the database but was unrepresentable in the
// client, so every `role === "hr"` check was a type error.
export type Role = "admin" | "hr" | "manager" | "field_officer" | "dealer" | "farmer";

export interface RegisterRequest {
  email: string;
  password: string;
  full_name: string;
  role: string;
  employee_id?: string;
  device_id?: string;
}

export interface RegisterResponse {
  id: string;
  email: string;
  full_name: string;
  role: Role;
  employee_id?: string;
}

export interface LoginRequest {
  email?: string;
  employee_id?: string;
  password: string;
  device_id?: string;
}

export interface TokenResponse {
  access_token: string;
  refresh_token: string;
  token_type: string;
  expires_in: number;
}

export interface CurrentUser {
  id: string;
  email: string;
  full_name: string;
  role: Role;
  is_active: boolean;
  employee_id?: string;
  device_id?: string;
  work_mode?: WorkMode;
}

export interface ApiErrorResponse {
  code: string;
  message: string;
  request_id?: string;
}
