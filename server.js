require('dotenv').config();
const express = require('express');
const helmet = require('helmet');
const cors = require('cors');
const { connectDB, getActiveColleges } = require('./src/db');
const collegeContext = require('./src/middleware/collegeContext');
const { edgeCache, noStore } = require('./src/middleware/edgeCache');

const studentsRouter = require('./src/routes/students');
const statsRouter = require('./src/routes/stats');
const filterRouter = require('./src/routes/filter');
const wrappedRouter = require('./src/routes/wrapped');
const subjectsRouter = require('./src/routes/subjects');
const { getSitemap } = require('./src/controllers/sitemapController');
const adminRouter = require('./src/routes/admin');

const app = express();
// Behind the deployment's reverse proxy: use the client IP from X-Forwarded-For (rate limits).
app.set('trust proxy', Number(process.env.TRUST_PROXY ?? 1));

app.use(helmet());
// Admin routes get a strict origin allow-list; the public API stays open to any origin.
const ADMIN_ORIGINS = (process.env.ADMIN_ORIGINS
  || 'https://www.resulthubnsut.com,https://resulthubnsut.com,http://localhost:3000')
  .split(',').map((o) => o.trim()).filter(Boolean);
const adminCors = cors({
  origin: ADMIN_ORIGINS,
  methods: ['GET', 'POST', 'PATCH', 'OPTIONS'],
  allowedHeaders: ['Authorization', 'Content-Type'],
  maxAge: 600,
});
app.use('/api/admin', adminCors);
app.use((req, res, next) => (req.path.startsWith('/api/admin') ? next() : cors()(req, res, next)));
app.use(express.json());
app.use(express.urlencoded({ extended: false }));

app.get('/health', noStore, (_req, res) => {
  res.json({ success: true, message: 'Server is running' });
});

/* Admin dashboard API (token-protected; docs/ADMIN_API.md) */
app.use('/api/admin', noStore, adminRouter);

/* Everything below is public and cached by Cloudflare */
app.use(edgeCache);

/* List available colleges */
app.get('/api/colleges', (_req, res) => {
  res.json({ success: true, data: getActiveColleges() });
});

/* All data routes are prefixed with /:college */
app.use('/api/:college/students', collegeContext, studentsRouter);
app.use('/api/:college/stats',    collegeContext, statsRouter);
app.use('/api/:college/filter',   collegeContext, filterRouter);
app.use('/api/:college/wrapped',  collegeContext, wrappedRouter);
app.use('/api/:college/subjects', collegeContext, subjectsRouter);
app.get('/api/:college/sitemap', collegeContext, getSitemap);

app.use((_req, res) => {
  res.status(404).json({ success: false, data: null, message: 'Route not found' });
});

// eslint-disable-next-line no-unused-vars
app.use((err, _req, res, _next) => {
  console.error(err);
  const status = err.status || err.statusCode || 500;
  res.status(status).json({
    success: false,
    data: null,
    message: err.message || 'Internal server error',
  });
});

const PORT = process.env.PORT || 3000;

const start = async () => {
  await connectDB();

  app.listen(PORT, () => {
    console.log(`Server listening on port ${PORT}`);
  });
};

start().catch((err) => {
  console.error('Failed to start server:', err.message);
  process.exit(1);
});

module.exports = app;
