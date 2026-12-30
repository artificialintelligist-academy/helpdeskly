-- PostgreSQL runs this the first time it starts, when its disk is empty. The
-- image makes only one user, postgres, who can do anything, even run programs.
-- So Helpdeskly gets one of its own, who can only use its database, and the
-- team's assistants another one, who can only read.
\getenv password HELPDESKLY_PASSWORD
\getenv reader_password HELPDESKLY_READER_PASSWORD
CREATE ROLE helpdeskly LOGIN PASSWORD :'password';
CREATE DATABASE helpdeskly OWNER helpdeskly;
-- The last one: the checks enter as this user to know that all of this ran.
CREATE ROLE helpdeskly_reader LOGIN PASSWORD :'reader_password' IN ROLE pg_read_all_data;