-- Pin the search_path of macro_observations_as_of (Supabase security advisor
-- "function_search_path_mutable"). The function body already uses
-- schema-qualified names, so an empty search_path changes nothing else.
ALTER FUNCTION public.macro_observations_as_of(TEXT, DATE, TEXT) SET search_path = '';
