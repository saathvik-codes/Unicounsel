#!/usr/bin/env python3
"""University store: reads universities from the database and scores matches against a student's answers."""

import json
import time

from db_config import get_db_connection

CACHE_SECONDS = 300

class UniversityStore:
    """Database-backed university data and match scoring"""
    
    def __init__(self):
        self._universities_cache = None
        self._loaded_at = 0.0
    
    def _parse_cost_str(self, cost_str):
        """Parse a cost string like 'AUD $40000-60000' into a float (average of range)."""
        if not cost_str:
            return None
        try:
            s = str(cost_str).strip()
            
            # Check for N/A or similar
            if s.upper() in ['N/A', 'NA', 'TBD', 'TBA', 'VARIES', '-', '']:
                return None
            
            # If there are semicolons, take the first value (e.g., "$1800 (UG); $1200 (PG)")
            if ';' in s:
                s = s.split(';')[0].strip()
            
            # Remove common tokens and symbols
            s = s.replace('~', '').replace('≈', '')  # Handle approximate symbols
            
            # Remove text in parentheses like "(International UG)"
            import re
            s = re.sub(r'\([^)]*\)', '', s)
            
            # Remove currency symbols and separators (but keep spaces for now to handle "35000 - 55000")
            for token in ['$', 'AUD', 'USD', 'EUR', 'ETB', 'Birr', ',']:
                s = s.replace(token, '')
            
            s = s.strip()
            
            # Handle ranges like "8500-12000" or "35000 - 55000" (with or without spaces)
            if '-' in s:
                # Split and strip spaces from each part
                parts = [p.strip() for p in s.split('-')]
                if len(parts) == 2 and parts[0] and parts[1]:
                    try:
                        val1 = float(parts[0])
                        val2 = float(parts[1])
                        return (val1 + val2) / 2.0
                    except:
                        pass
            
            # Remove any remaining spaces
            s = s.replace(' ', '')
            
            # Try to parse as a number
            return float(s) if s else None
        except Exception:
            return None
    
    def _parse_float(self, value):
        """Parse float value from string"""
        if not value:
            return None
        try:
            return float(value)
        except:
            return None
    
    def _load_universities(self):
        """Universities come from the database (TiDB), cached for a few minutes. There is no file fallback."""
        now = time.time()
        if self._universities_cache is not None and now - self._loaded_at < CACHE_SECONDS:
            return self._universities_cache
        conn = get_db_connection()
        if conn is None:
            print("University store: the database is unavailable")
            return self._universities_cache or []
        try:
            cur = conn.cursor()
            cur.execute("SELECT * FROM universities ORDER BY id")
            rows = [dict(r) for r in cur.fetchall()]
        except Exception as exc:
            print(f"University store: query failed: {exc}")
            return self._universities_cache or []
        finally:
            try:
                conn.close()
            except Exception:
                pass
        for row in rows:
            row['latitude'] = self._parse_float(row.get('latitude'))
            row['longitude'] = self._parse_float(row.get('longitude'))
        self._universities_cache, self._loaded_at = rows, now
        return rows

    def get_all_universities(self):
        """Get all universities from CSV"""
        return self._load_universities()
    
    def get_countries(self):
        """Get unique countries from universities"""
        universities = self._load_universities()
        countries = set()
        for uni in universities:
            country = uni.get('country')
            if country and country.strip():
                countries.add(country.strip())
        return sorted(list(countries))
    
    def search_universities(self, filters=None):
        """Search universities with filters"""
        universities = self._load_universities()
        
        if not filters:
            return universities
        
        filtered = universities
        
        # Filter by country
        if filters.get('country'):
            filtered = [u for u in filtered if u.get('country', '').lower() == filters['country'].lower()]
        
        # Filter by budget
        if filters.get('budget_min') or filters.get('budget_max'):
            budget_min = filters.get('budget_min', 0)
            budget_max = filters.get('budget_max', 999999999)
            filtered = [u for u in filtered 
                       if budget_min <= self._parse_cost_str(u.get('total_estimated_cost', '0')) <= budget_max]
        
        # Filter by program level
        if filters.get('program_level'):
            filtered = [u for u in filtered 
                       if filters['program_level'].lower() in u.get('program_level', '').lower()]
        
        # Filter by course/stream
        if filters.get('stream'):
            stream = filters['stream'].lower()
            filtered = [u for u in filtered 
                       if stream in u.get('course', '').lower()]
        
        return filtered
    


# Shared instance
uni_store = UniversityStore()
