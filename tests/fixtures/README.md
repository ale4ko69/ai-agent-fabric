# Legacy memory fixture

`fabric-0.1.31-memory.sqlite` was made from a SQLite backup of a project memory
database created by Fabric 0.1.31 (schema version 13). All original table rows
and SQLite sequence values were deleted with secure deletion enabled; only synthetic
`legacy-task` lifecycle rows were inserted before the file was vacuumed.
It contains no project-specific records. The test explicitly upgrades this older
database before restoring its claimed chat and approval wait.
